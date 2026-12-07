"""v4.0.27 (branch callrec-local-asr) 通话录音转文字 ›「云电脑本地（FunASR）」:

1. 转写方式: local (InstaBox cloud machine, FunASR paraformer-zh + fsmn-vad + ct-punc + cam++) or omni (主模型供应商
   qwen3.8-omni-flash). Not set = local when a cloud machine is set up, else omni. Machine = the one picked in 设置 when it
   is ready, else the first ready InstaBox machine.
2. A local run wakes the machine, holds an activity lease, uploads the file into ~/workspace/.aiw-callrec/, submits it to
   the resident server (asr-setup.sh submit / result), reads the JSON back and ALWAYS removes the job's files there.
3. Failure: the usual per-md5 back-off, the phone keeps the recording, no omni call unless local_fallback_omni is on.
4. FunASR sentence_info -> 「说话人A：…」lines (speakers lettered by who speaks first, consecutive sentences joined).
5. Neither the transcript nor the audio reaches the log.
6. 设置: 转写方式 / 机器 / 安装状态 / 「安装/更新本地转写」/ 测试转写 (local: 1 s of silence, with the time) on iOS + web;
   VM side deploy/vm/asr-setup.sh (version marker, background install only when wanted) + asr-server.py (127.0.0.1).
"""
import asyncio
import contextlib
import errno
import importlib.util
import json
import logging
import os
import re
import subprocess
import time

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from aiw_api import callrec as CR
from aiw_api.crypto import SecretBox
from aiw_api.oauth import manager
from aiw_api.store import Store

from test_v4024_call_recording import AUDIO, ROOT, FakeASR, FakeDrive, FakeLLM, md5, upload, wait

RO = "https://www.googleapis.com/auth/drive.readonly"
FILE = "https://www.googleapis.com/auth/drive.file"
SECRET_WORDS = "合同尾款三十七万下周二打到对公账户"
SENTENCES = [  # cam++ numbers speakers by cluster, not by who talks first: spk 1 opens the call
    {"spk": 1, "text": "喂，张总您好。", "start": 0, "end": 1200},
    {"spk": 0, "text": "你好，", "start": 1300, "end": 1800},
    {"spk": 0, "text": SECRET_WORDS + "。", "start": 1800, "end": 4200},
    {"spk": 1, "text": "好的，没问题。", "start": 4300, "end": 5200},
]


class FakeChannel:
    """A cloud machine: InstaBox exec running asr-setup.sh, vm-agent files.upload / files.read, wake + lease."""

    def __init__(self, machines=None, state="READY v1", result=None, job_error="", submit_ok=True, wake_error=None):
        self.ms = machines if machines is not None else [{"id": "cloud-a", "name": "云电脑A", "status": "ready", "ready": True}]
        self.state, self.result, self.job_error, self.submit_ok = state, result, job_error, submit_ok
        self.wake_error = wake_error
        self.fs: dict[str, bytes] = {}       # path under ~/workspace -> bytes
        self.scripts: dict[str, str] = {}
        self.cmds: list[str] = []
        self.wakes: list[str] = []
        self.holds: list[tuple] = []          # (mid, why, "enter"/"exit")
        self.pushed: list[str] = []
        self.jobs: dict[str, int] = {}
        self.polls_before_done = 2
        self.installs = 0

    def machines(self):
        return list(self.ms)

    async def running(self, mid):
        return True

    async def wake(self, mid):
        self.wakes.append(mid)
        if self.wake_error:
            raise RuntimeError(self.wake_error)

    @contextlib.asynccontextmanager
    async def hold(self, mid, why="callrec"):
        self.holds.append((mid, why, "enter"))
        try:
            yield
        finally:
            self.holds.append((mid, why, "exit"))

    async def exec(self, mid, cmd, timeout=60, stdin=None):
        self.cmds.append(cmd)
        m = re.search(r"cat > \$HOME/\.config/aiw/([\w.\-]+)\.new", cmd)
        if m:
            self.scripts[m.group(1)] = stdin or ""
            return {"stdout": "", "exitCode": 0}
        m = re.match(r"bash \$HOME/\.config/aiw/asr-setup\.sh (\w+)\s*(.*)$", cmd)
        assert m, cmd
        op, arg = m.group(1), m.group(2)
        if op == "info":
            return {"stdout": json.dumps({"status": self.state, "ver": 1, "free_gb": 9.5, "mem_gb": 7.7, "models_mb": 1800,
                                          "server": {"state": "ready", "busy": False, "rss_mb": 2400}}) + "\n"}
        if op == "install":
            self.installs += 1
            self.state = "INSTALLING 开始"
            return {"stdout": "INSTALLING 开始\n"}
        if op == "submit":
            path, job = re.match(r'"\$HOME/workspace/([^"]+)" (\S+)', arg).groups()
            assert path in self.fs, "submitted a file that was never uploaded"
            if not self.submit_ok:
                return {"stdout": json.dumps({"ok": False, "error": "本地转写服务没起来：MemoryError"})}
            self.jobs[job] = 0
            return {"stdout": json.dumps({"ok": True, "job": job})}
        if op == "result":
            job = arg.strip()
            n = self.jobs.get(job)
            if n is None:
                return {"stdout": json.dumps({"state": "unknown"})}
            self.jobs[job] = n + 1
            if n < self.polls_before_done:
                return {"stdout": json.dumps({"state": "loading" if n == 0 else "running"})}
            if self.job_error:
                return {"stdout": json.dumps({"state": "error", "error": self.job_error})}
            res = self.result if self.result is not None else {
                "ok": True, "engine": "funasr", "text": "".join(s["text"] for s in SENTENCES), "sentences": SENTENCES,
                "duration_s": 5.2, "elapsed_s": 0.9}
            self.fs[f".aiw-callrec/{job}.json"] = json.dumps(res, ensure_ascii=False).encode()
            # the server removes the input audio when the job ends
            for k in [k for k in self.fs if k.startswith(f".aiw-callrec/{job}.") and not k.endswith(".json")]:
                self.fs.pop(k)
            return {"stdout": json.dumps({"state": "done", "elapsed_s": 0.9})}
        if op == "clean":
            job = arg.strip()
            for k in [k for k in self.fs if k.startswith(f".aiw-callrec/{job}.")]:
                self.fs.pop(k)
            return {"stdout": '{"ok":true}'}
        raise AssertionError(cmd)

    async def push(self, mid, local, rel):
        with open(local, "rb") as f:
            self.fs[rel] = f.read()
        self.pushed.append(rel)
        return len(self.fs[rel])

    async def read(self, mid, rel):
        return self.fs[rel].decode()


def _mk(tmp_path, monkeypatch, chan=None, omni=None, settings=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    drive = FakeDrive()
    monkeypatch.setattr(CR, "TRANSPORT", httpx.MockTransport(drive.handler))
    monkeypatch.setattr(CR, "LOCAL_POLL", 0.01)
    store = Store(str(tmp_path / "c.db"))
    secrets = SecretBox(store, str(tmp_path))
    conns = manager(store, secrets)
    conns.set_provider_client("google", "cid.apps.googleusercontent.com", "sek")
    scope = f"openid email {RO} {FILE}"
    conns.save({"id": "google", "connector": "gmail", "name": "Google", "method": "native", "provider": "google",
                "services": ["gmail", "gdrive"], "status": "ok", "scope": scope})
    secrets.put_json("oauth_tok_google", {"access_token": "tok-1", "refresh_token": "r-1",
                                          "expires_at": time.time() + 3600, "scope": scope})
    if settings:
        store.kv_set(CR.SETTINGS_KEY, settings)
    chan = chan if chan is not None else FakeChannel()
    omni = omni or FakeASR(text="（omni）张总：好。")
    local = CR.LocalTranscriber(store, chan)
    app = FastAPI()
    llm = FakeLLM()
    tmp = tmp_path / "tmp"
    svc = CR.mount(app, store, secrets, None, lambda: None, conns=conns, llm=llm, transcriber=omni, tmp_dir=str(tmp),
                   local=local)
    return {"app": app, "svc": svc, "store": store, "drive": drive, "llm": llm, "omni": omni, "chan": chan, "tmp": tmp,
            "local": local}


# --------------------------------------------------------------------------------------------- 1. choosing
def test_mode_and_machine_selection(tmp_path, monkeypatch):
    two = [{"id": "cloud-x", "name": "X", "status": "installing", "ready": False},
           {"id": "cloud-a", "name": "A", "status": "ready", "ready": True},
           {"id": "cloud-b", "name": "B", "status": "ready", "ready": True}]
    env = _mk(tmp_path, monkeypatch, chan=FakeChannel(machines=two))
    tr, store = env["svc"].transcribe, env["store"]
    assert isinstance(tr, CR.AsrRouter)
    assert tr.mode() == "local"                       # a cloud machine is set up -> local by default
    assert env["local"].machine() == "cloud-a"        # first READY one (cloud-x is still installing)
    store.kv_set(CR.SETTINGS_KEY, {"local_machine": "cloud-b"})
    assert env["local"].machine() == "cloud-b"
    store.kv_set(CR.SETTINGS_KEY, {"local_machine": "cloud-x"})   # picked one not ready -> first ready
    assert env["local"].machine() == "cloud-a"
    store.kv_set(CR.SETTINGS_KEY, {"asr_mode": "omni"})
    assert tr.mode() == "omni" and tr.endpoint()["mode"] == "omni"
    # no cloud machine at all -> omni; an explicit local choice stays local (and fails clearly)
    env2 = _mk(tmp_path / "2", monkeypatch, chan=FakeChannel(machines=[]))
    assert env2["svc"].transcribe.mode() == "omni"
    env2["store"].kv_set(CR.SETTINGS_KEY, {"asr_mode": "local"})
    assert env2["svc"].transcribe.mode() == "local"
    with pytest.raises(CR.StepFail, match="没有可用的 InstaBox 云电脑"):
        asyncio.run(env2["svc"].transcribe(str(tmp_path)))
    assert env2["omni"].calls == 0


def test_mount_without_cloud_keeps_omni(tmp_path):
    store = Store(str(tmp_path / "c.db"))
    secrets = SecretBox(store, str(tmp_path))
    app = FastAPI()
    svc = CR.mount(app, store, secrets, None, lambda: None, conns=None, llm=FakeLLM(), tmp_dir=str(tmp_path / "t"))
    assert isinstance(svc.transcribe, CR.AsrRouter) and svc.transcribe.mode() == "omni"
    assert svc.local.chan is None and svc.local.machines() == []


# --------------------------------------------------------------------------------------------- 2. the local run
def test_local_pipeline_transfers_cleans_and_labels_speakers(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch)
    ch = env["chan"]
    with TestClient(env["app"]) as c:
        env["c"] = c
        rid = upload(c).json()["id"]
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert st["transcript_ok"] and st["summary_ok"] and st["drive_ok"] and st["delete_ok"]
        tr = c.get(f"/api/callrec/items/{rid}").json()["transcript"]
    assert tr == f"说话人A：喂，张总您好。\n说话人B：你好，{SECRET_WORDS}。\n说话人A：好的，没问题。"
    assert env["omni"].calls == 0
    assert ch.wakes == ["cloud-a"]
    assert ch.holds == [("cloud-a", "callrec", "enter"), ("cloud-a", "callrec", "exit")]
    assert len(ch.pushed) == 1 and re.fullmatch(r"\.aiw-callrec/cr[0-9a-f]{12}\.m4a", ch.pushed[0])
    job = ch.pushed[0].split("/")[1].split(".")[0]
    assert set(ch.scripts) == {"asr-setup.sh", "asr-server.py"}            # the API's own copies went first
    assert ch.scripts["asr-setup.sh"] == (ROOT / "deploy/vm/asr-setup.sh").read_text()
    assert any(cmd.endswith(f"clean {job}") for cmd in ch.cmds)
    assert ch.fs == {}                                                     # nothing of the call left on the machine
    assert os.listdir(env["tmp"]) == []                                    # nor on the server


def test_local_cleanup_even_when_the_job_fails_and_backoff(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch, chan=FakeChannel(job_error="音频解码失败（ffmpeg）"))
    ch = env["chan"]
    with TestClient(env["app"]) as c:
        env["c"] = c
        t0 = time.time()
        rid = upload(c).json()["id"]
        wait(env)
        st = c.get(f"/api/callrec/items/{rid}/status").json()
        assert not st["transcript_ok"] and not st["delete_ok"] and st["asr_fails"] == 1
        assert 590 <= st["retry_at"] - t0 <= 620                          # 10 min back-off, like the omni path
        assert "云电脑本地转写失败：音频解码失败（ffmpeg）" in st["error"]
        # the phone is not asked for the audio again before retry_at; force (立即处理一次) still can
        r = c.post("/api/callrec/check", json={"md5": md5(AUDIO), "size": len(AUDIO)}).json()
        assert r["need_audio"] is False and r["delete_ok"] is False
        r = c.post("/api/callrec/check", json={"md5": md5(AUDIO), "size": len(AUDIO), "force": True}).json()
        assert r["need_audio"] is True
    assert env["omni"].calls == 0                                          # no automatic fallback
    assert ch.fs == {} and any(" clean cr" in cmd for cmd in ch.cmds)
    assert ch.holds[-1][2] == "exit"


def test_upload_failure_and_submit_failure_still_clean(tmp_path, monkeypatch):
    class PushFails(FakeChannel):
        async def push(self, mid, local, rel):
            self.fs[rel] = b"partial"
            raise RuntimeError("放到电脑上失败：timeout")
    for ch, msg in ((PushFails(), "把录音传到云电脑失败：放到电脑上失败：timeout"),
                    (FakeChannel(submit_ok=False), "本地转写服务没有接收：本地转写服务没起来：MemoryError")):
        env = _mk(tmp_path / str(id(ch)), monkeypatch, chan=ch)
        p = tmp_path / f"{id(ch)}.m4a"
        p.write_bytes(AUDIO)
        with pytest.raises(CR.StepFail) as ei:
            asyncio.run(env["svc"].transcribe(str(p)))
        assert msg in str(ei.value)
        assert ch.fs == {} and any(" clean cr" in c for c in ch.cmds) and ch.holds[-1][2] == "exit"


def test_wake_failure_no_upload(tmp_path, monkeypatch):
    ch = FakeChannel(wake_error="InstaBox 连续运行满 8 小时后的强制冷却期，约 7 分钟后可再次启动")
    env = _mk(tmp_path, monkeypatch, chan=ch)
    p = tmp_path / "a.m4a"
    p.write_bytes(AUDIO)
    with pytest.raises(CR.StepFail, match="唤醒云电脑失败：InstaBox 连续运行满 8 小时"):
        asyncio.run(env["svc"].transcribe(str(p)))
    assert ch.pushed == [] and ch.holds == []


def test_not_installed_starts_install_installing_and_failed_messages(tmp_path, monkeypatch):
    monkeypatch.setenv("AIW_CALLREC_INSTALL_POLL", "0.01")
    ch = FakeChannel(state="NONE")
    env = _mk(tmp_path, monkeypatch, chan=ch)
    p = tmp_path / "a.m4a"
    p.write_bytes(AUDIO)

    async def go():
        with pytest.raises(CR.StepFail, match="已开始自动安装"):
            await env["svc"].transcribe(str(p))
        await asyncio.sleep(0.05)
        assert ch.installs == 1 and ch.pushed == []
        ch.state = "INSTALLING 模型 2/4 fsmn-vad（已下载共 980 MB，全部约 2.3 GB）"
        with pytest.raises(CR.StepFail, match="正在安装（模型 2/4 fsmn-vad"):
            await env["svc"].transcribe(str(p))
        ch.state = "FAILED 连不上 ModelScope（www.modelscope.cn 域名解析失败，云电脑可能没有外网或 DNS 异常）"
        await asyncio.sleep(0.05)
        with pytest.raises(CR.StepFail, match="安装失败：连不上 ModelScope"):
            await env["svc"].transcribe(str(p))
        assert ch.installs == 1        # a failed install waits for the 设置 button
        for t in env["local"]._watch.values():
            t.cancel()
    asyncio.run(go())
    assert env["omni"].calls == 0


def test_fallback_to_omni_only_when_enabled(tmp_path, monkeypatch):
    env = _mk(tmp_path, monkeypatch, chan=FakeChannel(job_error="MemoryError"), settings={"local_fallback_omni": True})
    p = tmp_path / "a.m4a"
    p.write_bytes(AUDIO)
    assert asyncio.run(env["svc"].transcribe(str(p))) == "（omni）张总：好。"
    assert env["omni"].calls == 1
    env["omni"].fail = True
    with pytest.raises(CR.StepFail, match="回退到 omni 也失败"):
        asyncio.run(env["svc"].transcribe(str(p)))


# --------------------------------------------------------------------------------------------- 3. parsing
def test_speaker_label_parsing():
    assert CR.format_speakers(SENTENCES).splitlines()[0] == "说话人A：喂，张总您好。"
    assert CR.format_speakers([], "整段文字") == "整段文字"
    assert CR.format_speakers([{"text": "没有说话人编号", "start": 0}]) == "说话人A：没有说话人编号"
    three = [{"spk": 2, "text": "甲", "start": 0}, {"spk": 0, "text": "乙", "start": 5}, {"spk": 1, "text": "丙", "start": 9},
             {"spk": 2, "text": "丁", "start": 12}, {"spk": 0, "text": "  ", "start": 13}]
    assert CR.format_speakers(three) == "说话人A：甲\n说话人B：乙\n说话人C：丙\n说话人A：丁"
    # out of order input is sorted by start time
    assert CR.format_speakers(list(reversed(SENTENCES))).startswith("说话人A：喂")
    r = CR.parse_local_result(json.dumps({"ok": True, "sentences": SENTENCES, "duration_s": 5.2, "elapsed_s": 0.9}))
    assert r["speakers"] == 2 and r["duration_s"] == 5.2
    with pytest.raises(CR.StepFail, match="不是 JSON"):
        CR.parse_local_result("Traceback ...")
    with pytest.raises(CR.StepFail, match="云电脑本地转写失败：模型没有加载"):
        CR.parse_local_result({"ok": False, "error": "模型没有加载"})
    assert CR.status_line("READY v1") == {"state": "ready", "detail": "v1"}
    assert CR.status_line("FAILED 磁盘空间不足：剩余 3.1 GB")["state"] == "failed"
    assert CR.status_line("")["state"] == "none"


# --------------------------------------------------------------------------------------------- 4. privacy
def test_transcript_and_audio_never_logged(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    env = _mk(tmp_path, monkeypatch)
    with TestClient(env["app"]) as c:
        env["c"] = c
        upload(c)
        wait(env)
    text = "\n".join(r.getMessage() for r in caplog.records)
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("aiw"))
    assert "callrec local asr: machine=cloud-a job=cr" in ours           # ids / timings are logged
    for bad in (SECRET_WORDS, "张总您好", "没问题", AUDIO[:16].decode("latin-1")):
        assert bad not in text                                            # no logger at all saw the call
    assert "13800138000" not in ours


# --------------------------------------------------------------------------------------------- 5. routes
def test_settings_routes_install_and_test(tmp_path, monkeypatch):
    monkeypatch.setenv("AIW_CALLREC_INSTALL_POLL", "0.01")
    ch = FakeChannel(state="NONE")
    env = _mk(tmp_path, monkeypatch, chan=ch)
    with TestClient(env["app"]) as c:
        s = c.get("/api/callrec/settings").json()
        assert s["asr_mode"] == "" and s["asr_mode_effective"] == "local"
        assert [m["id"] for m in s["asr_modes"]] == ["local", "omni"]
        assert s["local"]["machine"] == "cloud-a" and s["local"]["engine"].startswith("FunASR")
        assert s["asr"]["mode"] == "local" and "FunASR" in s["asr"]["model"]
        assert c.put("/api/callrec/settings", json={"asr_mode": "whisper"}).status_code == 400
        assert c.put("/api/callrec/settings", json={"local_machine": "cloud-zz"}).status_code == 400
        s = c.put("/api/callrec/settings", json={"asr_mode": "omni", "local_fallback_omni": True}).json()
        assert s["asr_mode_effective"] == "omni" and s["local"]["fallback_omni"] is True
        s = c.put("/api/callrec/settings", json={"asr_mode": "auto"}).json()
        assert s["asr_mode"] == "" and s["asr_mode_effective"] == "local"
        st = c.get("/api/callrec/local?refresh=1").json()
        assert st["state"] == "none" and st["info"]["free_gb"] == 9.5
        # 安装/更新本地转写 -> background install, the API keeps the lease until READY
        r = c.post("/api/callrec/local/install", json={"update": True}).json()
        assert r["state"] == "installing"
        for _ in range(100):
            if ch.installs:
                break
            time.sleep(0.02)
        assert ch.installs == 1 and any(cmd.endswith("install --update") for cmd in ch.cmds)
        ch.state = "READY v1"
        for _ in range(200):
            if c.get("/api/callrec/local").json()["state"] == "ready":
                break
            time.sleep(0.02)
        assert c.get("/api/callrec/local").json()["state"] == "ready"
        assert ("cloud-a", "asr-install", "exit") in ch.holds
        # 测试转写 on the local mode: 1 s of built-in silence, end to end, with the time
        ch.result = {"ok": True, "sentences": [], "text": "", "duration_s": 1.0, "elapsed_s": 0.2}
        t = c.post("/api/callrec/test_asr", json={}).json()
        assert t["ok"] and t["mode"] == "local" and t["chars"] == 0 and t["ms"] >= 0 and t["provider"] == "云电脑A"
        assert ch.fs == {}
        t = c.post("/api/callrec/test_asr", json={"mode": "omni"}).json()   # FakeASR has no probe -> Transcriber
        assert t["mode"] == "omni"
        assert c.post("/api/callrec/local/install", json={"machine": "nope"}).status_code == 400


# --------------------------------------------------------------------------------------------- 6. VM side + clients
def _server_mod():
    spec = importlib.util.spec_from_file_location("asr_server", ROOT / "deploy/vm/asr-server.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_vm_scripts():
    sh = (ROOT / "deploy/vm/asr-setup.sh").read_text()
    assert subprocess.run(["bash", "-n", str(ROOT / "deploy/vm/asr-setup.sh")]).returncode == 0
    assert re.search(r"^VER=\d+$", sh, re.M) and 'MARK=$S/asr-ready-v$VER' in sh and "asr-wanted" in sh
    assert "download.pytorch.org/whl/cpu" in sh and "funasr modelscope" in sh and "NEED_GB" in sh
    assert "grep -q '^FAILED'" in sh                    # auto never loops on a failed install
    srv = (ROOT / "deploy/vm/asr-server.py").read_text()
    assert '("127.0.0.1", PORT)' in srv and "0.0.0.0" not in srv
    for alias in ("paraformer-zh", "fsmn-vad", "ct-punc", "cam++"):
        assert f'"{alias}"' in srv
    m = _server_mod()
    assert "磁盘空间不足" in m.explain(OSError(errno.ENOSPC, "No space left on device"))
    assert "域名解析失败" in m.explain(ConnectionError("Temporary failure in name resolution"))
    assert "超时" in m.explain(TimeoutError("read timed out"))
    assert "HTTP 404" in m.explain(RuntimeError("404 Client Error: Not Found for url"))
    cloud = (ROOT / "deploy/cloud/aiw-cloud.sh").read_text()
    assert "asr_bg()" in cloud and re.search(r"toolbox_bg\n  asr_bg\n", cloud)
    agent = (ROOT / "vm-agent/vm_agent/server/websocket.py").read_text()
    assert "_kick_asr()" in agent and '"asr-wanted"' in agent


def test_server_rejects_files_outside_the_jobs_folder(tmp_path, monkeypatch):
    m = _server_mod()
    monkeypatch.setattr(m, "JOBS", tmp_path / "jobs")
    (tmp_path / "jobs").mkdir()
    svc = m.Service()
    (tmp_path / "x.wav").write_bytes(b"RIFF")
    assert svc.submit(str(tmp_path / "x.wav"), "j1")["ok"] is False
    (tmp_path / "jobs" / "j2.wav").write_bytes(b"RIFF")
    r = svc.submit(str(tmp_path / "jobs" / "j2.wav"), "j2;rm -rf /")
    assert r["ok"] and r["job"] == "j2rm-rf"


def test_clients_have_local_controls():
    ios = (ROOT / "apps/ios/Sources/CallRecorderView.swift").read_text()
    for s in ("/api/callrec/local", "/api/callrec/local/install", "安装/更新本地转写", "asr_mode", "local_machine",
              "云电脑本地（FunASR）", "test_asr"):
        assert s in ios, s
    web = (ROOT / "apps/web/callrec.js").read_text()
    for s in ("/api/callrec/local", "/api/callrec/local/install", "安装/更新本地转写", "asr_mode", "local_machine",
              "crTestAsr"):
        assert s in web, s
