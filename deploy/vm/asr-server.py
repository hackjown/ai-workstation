#!/usr/bin/env python3
"""Local Chinese call transcription on an AI Workstation computer (InstaBox cloud machine, CPU only): FunASR
paraformer-zh + fsmn-vad + ct-punc + cam++ (speaker diarisation), loaded ONCE and kept in a resident process.

Started and driven by deploy/vm/asr-setup.sh (start / submit / result); the AIW API (services/api/aiw_api/callrec.py,
「云电脑本地（FunASR）」) uploads a recording into ~/workspace/.aiw-callrec/, submits it, polls the result, reads the JSON
and removes every file of the job.

  asr-server.py serve       HTTP on 127.0.0.1 only (AIW_ASR_PORT, default 17861):
      GET  /health              {ok, state: loading|ready|error, error, busy, queued, rss_mb, peak_rss_mb, load_s, ver}
      POST /submit {path, job, speakers?}  queue one file (must be inside the jobs folder) -> {ok, job}
                                 speakers: 2 (default) = cam++ clusters into two people; 0 = cam++ decides;
                                 -1 = v2 分声道: one person per file, NO cam++ - paraformer + vad + punc with
                                 sentence timestamps only (the API merges 我 / 对方 by those times)
      GET  /result?job=ID       {state: queued|running|done|error|unknown, error?, elapsed_s?, duration_s?}
                                 done -> the transcript JSON is in <jobs>/<job>.json
  asr-server.py selftest    load the models, run 1 s of silence, print {ok, load_s, rss_mb, peak_rss_mb}
  asr-server.py download    fetch the four models from ModelScope with progress (used by asr-setup.sh install)

Privacy: the audio and the transcript never go to the log (job ids, durations and sizes only). The input audio is
deleted as soon as the job finishes (success or not); leftovers older than 2 h are swept on start and per job.
The process exits after AIW_ASR_IDLE seconds without work (default 1800) to give its 2-3 GB of RAM back.
"""
from __future__ import annotations

import copy
import errno
import json
import logging
import os
import queue
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VER = 2   # v2: speakers=-1 (one channel = one person, no cam++, sentence timestamps)
HOME = Path.home()
CFG = HOME / ".config" / "aiw"
JOBS = Path(os.environ.get("AIW_ASR_JOBS") or HOME / "workspace" / ".aiw-callrec")
PORT = int(os.environ.get("AIW_ASR_PORT", "17861"))
IDLE = float(os.environ.get("AIW_ASR_IDLE", "1800"))
THREADS = int(os.environ.get("AIW_ASR_THREADS", "0")) or max(1, (os.cpu_count() or 4))
STATUS = CFG / "asr.status"
MODEL_MAP = CFG / "asr-models.json"   # alias -> local model folder (written by `download`): loading needs no network
# a phone call has two people: cam++ clusters into exactly this many speakers (0 = let it decide; it tends to split one
# voice into several on short calls)
SPEAKERS = int(os.environ.get("AIW_ASR_SPEAKERS", "2"))
# FunASR model aliases (funasr/download/name_maps_from_hub.py) -> ModelScope ids; revision "master", FunASR's default
MODELS = [
    ("paraformer-zh", "iic/speech_seaco_paraformer_large_asr_nat-zh-cn-16k-common-vocab8404-pytorch"),
    ("fsmn-vad", "iic/speech_fsmn_vad_zh-cn-16k-common-pytorch"),
    ("ct-punc", "iic/punc_ct-transformer_cn-en-common-vocab471067-large"),
    ("cam++", "iic/speech_campplus_sv_zh-cn_16k-common"),
]
MS_HOST = "www.modelscope.cn"

log = logging.getLogger("aiw.asr")


def rss_mb() -> int:
    try:
        with open("/proc/self/status") as f:
            for ln in f:
                if ln.startswith("VmRSS:"):
                    return int(ln.split()[1]) // 1024
    except OSError:
        pass
    return 0


def peak_mb() -> int:
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) // 1024


def sweep(older_than: float = 7200):
    with_err = 0
    try:
        for p in JOBS.iterdir():
            try:
                if time.time() - p.stat().st_mtime > older_than:
                    p.unlink()
            except OSError:
                with_err += 1
    except OSError:
        pass
    return with_err


# ------------------------------------------------------------------------------------------------ models
def cache_base() -> Path:
    return Path(os.environ.get("MODELSCOPE_CACHE") or HOME / ".cache" / "modelscope")


def _du(p: Path) -> int:
    n = 0
    for root, _d, files in os.walk(p):
        for f in files:
            try:
                n += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return n


def explain(ex: BaseException) -> str:
    """A ModelScope / disk failure in words the 设置 page can show."""
    s = f"{type(ex).__name__}: {ex}"
    low = s.lower()
    if isinstance(ex, OSError) and getattr(ex, "errno", None) == errno.ENOSPC or "no space left" in low:
        return "磁盘空间不足（模型约 2.3 GB，加上 torch 等约 3.5 GB，安装需要至少 6 GB 空闲）"
    if any(k in low for k in ("name or service not known", "temporary failure in name resolution", "nodename nor servname")):
        return f"连不上 ModelScope（{MS_HOST} 域名解析失败，云电脑可能没有外网或 DNS 异常）"
    if any(k in low for k in ("timed out", "timeout")):
        return f"连接 ModelScope（{MS_HOST}）超时，网络太慢或被拦截：{s[:160]}"
    if any(k in low for k in ("connectionerror", "connection refused", "connection reset", "max retries", "ssl")):
        return f"连不上 ModelScope（{MS_HOST}）：{s[:160]}"
    for code in ("401", "403", "404", "429", "500", "502", "503"):
        if f" {code}" in s or f"{code} client error" in low or f"{code} server error" in low:
            return f"ModelScope 返回 HTTP {code}：{s[:160]}"
    return s[:200]


def download() -> int:
    """Fetch the four models (ModelScope) one by one; progress -> asr.status. Exit 0 ok, 3 = failed (reason printed)."""
    try:
        from modelscope.hub.snapshot_download import snapshot_download
    except Exception as ex:  # noqa: BLE001
        print(f"modelscope 没装好：{explain(ex)}")
        return 3
    CFG.mkdir(parents=True, exist_ok=True)
    dirs: dict = {}
    for i, (alias, mid) in enumerate(MODELS, 1):
        box: dict = {}

        def run():
            try:
                box["dir"] = snapshot_download(mid)
            except BaseException as ex:  # noqa: BLE001
                box["err"] = ex
        t = threading.Thread(target=run, daemon=True)
        t.start()
        while t.is_alive():
            mb = _du(cache_base()) // (1024 * 1024)
            STATUS.write_text(f"INSTALLING 模型 {i}/{len(MODELS)} {alias}（已下载共 {mb} MB，全部约 2.3 GB）\n")
            t.join(5)
        if "err" in box:
            print(f"{alias} 下载失败：{explain(box['err'])}")
            return 3
        dirs[alias] = str(box.get("dir") or "")
    MODEL_MAP.write_text(json.dumps(dirs, ensure_ascii=False, indent=1))
    return 0


def model_ref(alias: str) -> str:
    """The local folder `download` saved for this alias (no hub round trip at load), else the alias itself."""
    try:
        d = json.loads(MODEL_MAP.read_text()).get(alias) or ""
        if d and (Path(d) / "configuration.json").is_file():
            return d
    except (OSError, ValueError):
        pass
    return alias


class Engine:
    def __init__(self):
        self.model = None
        self.state, self.error, self.load_s = "loading", "", 0.0

    def load(self):
        t0 = time.monotonic()
        try:
            import torch
            torch.set_num_threads(THREADS)
            from funasr import AutoModel
            kw = dict(model=model_ref(MODELS[0][0]), vad_model=model_ref(MODELS[1][0]), punc_model=model_ref(MODELS[2][0]),
                      spk_model=model_ref(MODELS[3][0]), hub="ms", device="cpu", disable_update=True, ncpu=THREADS)
            self.model = AutoModel(**kw)
            self.state = "ready"
        except BaseException as ex:  # noqa: BLE001
            self.state, self.error = "error", explain(ex)
            log.warning("model load failed: %s", type(ex).__name__)
        self.load_s = round(time.monotonic() - t0, 1)

    @staticmethod
    def to_wav(src: Path, dst: Path) -> float:
        """Any recording (m4a / caf / amr ...) -> 16 kHz mono wav with ffmpeg; returns the duration in seconds."""
        ff = shutil.which("ffmpeg")
        if not ff:
            if src.suffix.lower() == ".wav":
                shutil.copyfile(src, dst)
            else:
                raise RuntimeError("云电脑上没有 ffmpeg，不能解码这种录音格式")
        else:
            r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn", "-ac", "1",
                                "-ar", "16000", "-c:a", "pcm_s16le", str(dst)], capture_output=True, timeout=600)
            if r.returncode != 0:
                raise RuntimeError("音频解码失败（ffmpeg）")
        return max(0.0, (dst.stat().st_size - 44) / 32000.0)

    def transcribe(self, src: Path, speakers: int = SPEAKERS) -> dict:
        if self.state != "ready":
            raise RuntimeError(self.error or "模型没有加载")
        wav = JOBS / f".{uuid.uuid4().hex[:8]}.16k.wav"
        try:
            dur = self.to_wav(src, wav)
            t0 = time.monotonic()
            if dur < 0.3:
                res = [{"text": "", "sentence_info": []}]
            elif speakers < 0:   # one channel = one person: no cam++
                res = self._one_voice(str(wav))
            else:
                kw = {"preset_spk_num": speakers} if speakers > 0 else {}
                try:
                    res = self.model.generate(input=str(wav), batch_size_s=300, batch_size_threshold_s=60, **kw)
                except Exception as ex:  # noqa: BLE001 - cam++ clustering can fail on very short / one-voice audio
                    if "spk" in str(ex).lower() or "cluster" in str(ex).lower() or "sentence" in str(ex).lower():
                        log.info("speaker clustering failed (%s): transcript without speakers", type(ex).__name__)
                        res = self._no_spk(str(wav))
                    else:
                        raise
            el = time.monotonic() - t0
        finally:
            try:
                wav.unlink()
            except OSError:
                pass
        r0 = (res or [{}])[0] if isinstance(res, list) else {}
        sents = []
        for s in r0.get("sentence_info") or []:
            txt = str(s.get("text") or s.get("sentence") or "").strip()
            if txt:
                sents.append({"spk": s.get("spk", 0), "text": txt, "start": s.get("start", 0), "end": s.get("end", 0)})
        return {"ok": True, "engine": "funasr", "models": [m[0] for m in MODELS], "text": str(r0.get("text") or ""),
                "sentences": sents, "duration_s": round(dur, 2), "elapsed_s": round(el, 2),
                "rtf": round(el / dur, 3) if dur else 0, "peak_rss_mb": peak_mb()}

    def _one_voice(self, wav: str):
        """paraformer + vad + punc with sentence timestamps, WITHOUT cam++: a shallow copy of the loaded AutoModel with
        spk_model=None shares every loaded network (no second copy in RAM). No sentence_info back (an older FunASR) ->
        one sentence spanning the token timestamps, else starting at 0."""
        if not hasattr(self, "_mono"):
            m = copy.copy(self.model)
            m.spk_model = None
            m.kwargs = dict(getattr(self.model, "kwargs", {}) or {}, sentence_timestamp=True)
            self._mono = m
        try:
            res = self._mono.generate(input=wav, batch_size_s=300, batch_size_threshold_s=60, sentence_timestamp=True,
                                      output_timestamp=True, return_time_stamps=True, return_spk_res=False)
        except Exception as ex:  # noqa: BLE001
            log.info("one-voice pass failed (%s): plain model", type(ex).__name__)
            res = self._no_spk(wav)
        r0 = (res or [{}])[0] if isinstance(res, list) else {}
        if not r0.get("sentence_info") and str(r0.get("text") or "").strip():
            ts = r0.get("timestamp") or []
            st = ts[0][0] if ts and isinstance(ts[0], (list, tuple)) else 0
            en = ts[-1][1] if ts and isinstance(ts[-1], (list, tuple)) else 0
            r0["sentence_info"] = [{"text": r0["text"], "start": st, "end": en, "spk": 0}]
        return [r0]

    def _no_spk(self, wav: str):
        from funasr import AutoModel
        if not hasattr(self, "_plain"):
            self._plain = AutoModel(model=model_ref(MODELS[0][0]), vad_model=model_ref(MODELS[1][0]),
                                    punc_model=model_ref(MODELS[2][0]), hub="ms",
                                    device="cpu", disable_update=True, ncpu=THREADS, sentence_timestamp=True)
        return self._plain.generate(input=wav, batch_size_s=300, sentence_timestamp=True)


# ------------------------------------------------------------------------------------------------ service
class Service:
    def __init__(self):
        self.engine = Engine()
        self.q: "queue.Queue[tuple[str, Path, int]]" = queue.Queue()
        self.jobs: dict[str, dict] = {}
        self.busy = False
        self.last = time.time()

    def submit(self, path: str, job: str, speakers: int = SPEAKERS) -> dict:
        p = Path(path).expanduser().resolve()
        if JOBS.resolve() not in p.parents or not p.is_file():
            return {"ok": False, "error": "文件不在转写临时目录里或不存在"}
        job = "".join(c for c in (job or uuid.uuid4().hex[:12]) if c.isalnum() or c in "-_")[:40]
        self.jobs[job] = {"state": "queued", "at": time.time()}
        self.q.put((job, p, max(-1, min(int(speakers), 10))))
        self.last = time.time()
        return {"ok": True, "job": job}

    def worker(self):
        self.engine.load()
        while True:
            try:
                job, p, spk = self.q.get(timeout=30)
            except queue.Empty:
                if not self.busy and time.time() - self.last > IDLE:
                    log.info("idle %.0f s: exiting to free memory", IDLE)
                    os._exit(0)
                continue
            self.busy = True
            self.jobs[job] = {"state": "running", "at": time.time()}
            t0 = time.monotonic()
            try:
                out = self.engine.transcribe(p, spk)
                tmp = JOBS / f".{job}.json.part"
                tmp.write_text(json.dumps(out, ensure_ascii=False))
                os.replace(tmp, JOBS / f"{job}.json")
                self.jobs[job] = {"state": "done", "elapsed_s": out["elapsed_s"], "duration_s": out["duration_s"]}
                log.info("job %s done: %.1f s audio in %.1f s, %d sentences", job, out["duration_s"], out["elapsed_s"],
                         len(out["sentences"]))
            except BaseException as ex:  # noqa: BLE001
                self.jobs[job] = {"state": "error", "error": explain(ex) if not isinstance(ex, RuntimeError) else str(ex)[:200]}
                log.warning("job %s failed: %s (%.1f s)", job, type(ex).__name__, time.monotonic() - t0)
            finally:
                try:
                    p.unlink()   # the recording goes as soon as the job ends
                except OSError:
                    pass
                self.busy = False
                self.last = time.time()
                sweep()
                for k in [k for k, v in self.jobs.items() if time.time() - float(v.get("at") or time.time()) > 7200]:
                    self.jobs.pop(k, None)

    def health(self) -> dict:
        e = self.engine
        return {"ok": e.state == "ready", "state": e.state, "error": e.error, "busy": self.busy, "queued": self.q.qsize(),
                "rss_mb": rss_mb(), "peak_rss_mb": peak_mb(), "load_s": e.load_s, "ver": VER, "threads": THREADS}


def serve():
    JOBS.mkdir(parents=True, exist_ok=True)
    os.chmod(JOBS, 0o700)
    sweep()
    svc = Service()
    threading.Thread(target=svc.worker, daemon=True).start()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):   # no request lines (paths would name the job file only, but keep it quiet)
            pass

        def _send(self, code: int, obj: dict):
            b = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/health":
                return self._send(200, svc.health())
            if u.path == "/result":
                job = (parse_qs(u.query).get("job") or [""])[0]
                st = dict(svc.jobs.get(job) or {"state": "unknown"})
                if st["state"] == "queued" and svc.engine.state == "loading":
                    st["state"] = "loading"
                if svc.engine.state == "error" and st["state"] in ("queued", "loading"):
                    st = {"state": "error", "error": svc.engine.error}
                return self._send(200, st)
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if urlparse(self.path).path != "/submit":
                return self._send(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 65536)) or b"{}")
            except (ValueError, OSError):
                return self._send(400, {"ok": False, "error": "bad json"})
            try:
                spk = int(body.get("speakers", SPEAKERS))
            except (TypeError, ValueError):
                spk = SPEAKERS
            r = svc.submit(str(body.get("path") or ""), str(body.get("job") or ""), spk)
            self._send(200 if r.get("ok") else 400, r)

    srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)   # loopback only: never published
    log.info("asr-server v%s on 127.0.0.1:%s (threads %s)", VER, PORT, THREADS)
    srv.serve_forever()


def selftest() -> int:
    import wave
    JOBS.mkdir(parents=True, exist_ok=True)
    e = Engine()
    e.load()
    out = {"ok": e.state == "ready", "load_s": e.load_s, "error": e.error}
    if e.state == "ready":
        fd, p = tempfile.mkstemp(suffix=".wav", dir=str(JOBS))
        os.close(fd)
        with wave.open(p, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 16000)
        try:
            r = e.transcribe(Path(p))
            out["elapsed_s"] = r["elapsed_s"]
        except Exception as ex:  # noqa: BLE001
            out.update(ok=False, error=str(ex)[:200])
        finally:
            os.path.exists(p) and os.unlink(p)
    out.update(rss_mb=rss_mb(), peak_rss_mb=peak_mb())
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if cmd == "serve":
        serve()
    elif cmd == "selftest":
        sys.exit(selftest())
    elif cmd == "download":
        sys.exit(download())
    else:
        print(__doc__)
        sys.exit(2)
