"""V1.4: InstaBox cloud computers added from 设置."""
import asyncio
import json
import os

import httpx
import pytest

os.environ.setdefault("AIW_SECRET_KEY", "test-key")


def fake_instabox(state):
    calls = state.setdefault("calls", [])

    def handler(req: httpx.Request):
        p, m = req.url.path, req.method
        body = json.loads(req.content or b"{}") if req.content else {}
        calls.append((m, p, body.get("cmd", "")[:120] if isinstance(body, dict) else ""))
        if req.headers.get("X-API-Key") != "ibk_test":
            return httpx.Response(401, json={"error": {"code": "unauthenticated", "message": "bad key"}})
        if p == "/v1/me":
            return httpx.Response(200, json={"email": "a@b.c", "allowedSpecs": [{"vcpus": 4}]})
        if p == "/v1/machines/m_1" and m == "GET":
            return httpx.Response(200, json={"id": "m_1", "state": state.get("vm", "running"), "cooldownUntil": None,
                                             "autoSuspendAfterSeconds": 1800, "maxRunMinutes": 480})
        if p.endswith("/resume"):
            if state.get("fail_resume"):
                state["vm"] = state.get("after_fail_resume", "stopped")
                return httpx.Response(409, json={"error": {"code": "invalid_state", "message": "cannot resume"}})
            state["vm"] = "running"
            return httpx.Response(202, json={"id": "op1", "state": "queued", "machineId": "m_1"})
        if p.endswith("/stop"):
            state["vm"] = "stopped"
            state["desktop_running"] = False
            return httpx.Response(202, json={"id": "op1", "state": "queued", "machineId": "m_1"})
        if p.endswith("/start"):
            state["vm"] = "running"
            return httpx.Response(202, json={"id": "op1", "state": "queued", "machineId": "m_1"})
        if p == "/v1/operations/op1":
            return httpx.Response(200, json={"id": "op1", "state": "succeeded"})
        if p.endswith("/exec"):
            cmd = body["cmd"]
            if "__AIW_CWD_" in cmd:
                import re as _re
                m_tok = _re.search(r"(__AIW_CWD_[a-f0-9]+__:)", cmd)
                mark = m_tok.group(1) if m_tok else ""
                out = f"hello-term\n{mark}/home/user/work\n"
                return httpx.Response(200, json={"stdout": out, "stderr": "", "exitCode": 0})
            if "status" in cmd:
                out = "INSTALLED"
            elif "ensure" in cmd:
                assert body["envs"]["VM_AGENT_TOKEN"] == "agent-secret"
                out = state.get("ensure_out", "AGENT_STARTED")
            else:
                out = "INSTALLING start"
            return httpx.Response(200, json={"stdout": out, "stderr": "", "exitCode": 0})
        if p.endswith("/desktop"):
            act = body.get("action")
            state.setdefault("desktop_actions", []).append(act)
            if act == "start":
                state["desktop_running"] = True
            return httpx.Response(200, json={"running": state.get("desktop_running", True)})
        if p.endswith("/desktop/stream"):
            return httpx.Response(200, json={"url": "https://view.instabox.sh/x", "expiresAt": "z"})
        if p.endswith("/ports"):
            return httpx.Response(200, json={"url": "https://8765-1.instabox.tech"})
        if "/activity-leases/" in p:
            if m == "PUT":
                state["last_lease_ttl"] = body.get("ttlSeconds")
            return httpx.Response(200, json={"id": "l"})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": p}})
    return httpx.MockTransport(handler)


@pytest.fixture
def mgr(tmp_path):
    from aiw_api.cloud import CloudManager
    from aiw_api.crypto import SecretBox
    from aiw_api.store import Store
    store = Store(str(tmp_path / "db.sqlite"))
    state = {}
    dropped = []
    m = CloudManager(store, SecretBox(store, str(tmp_path)), "agent-secret", transport=fake_instabox(state),
                     on_change=dropped.append)
    return m, store, state, dropped


async def test_add_existing_machine_installs_and_publishes(mgr):
    m, store, state, dropped = mgr
    from aiw_api.cloud import CloudError
    with pytest.raises(CloudError):
        await m.add("box", "ibk_wrong", "m_1")
    e = await m.add("My Box", "ibk_test", "m_1")
    mid = e["id"]
    assert mid == "cloud-my-box" and store.machine(mid)["provider"] == "instabox"
    await m._jobs[mid]
    ent = m.entry(mid)
    assert ent["status"] == "ready", ent
    row = store.machine(mid)
    assert row["agent_endpoint"] == "wss://8765-1.instabox.tech" and row["provider_vm_id"] == "m_1"
    cmds = [c for _, p, c in state["calls"] if p.endswith("/exec")]
    assert any("cat > " in c for c in cmds) and any("ensure" in c for c in cmds)
    assert mid in dropped


async def test_wake_resumes_paused_machine_and_hold_leases(mgr):
    m, store, state, dropped = mgr
    e = await m.add("b", "ibk_test", "m_1")
    await m._jobs[e["id"]]
    state["vm"] = "paused"
    state["calls"].clear()
    await m.wake(e["id"])
    paths = [p for _, p, _ in state["calls"]]
    assert any(p.endswith("/resume") for p in paths) and any("/activity-leases/" in p for p in paths)
    state["calls"].clear()
    async with m.hold(e["id"]):
        await asyncio.sleep(0.05)
    ms = [(mm, p) for mm, p, _ in state["calls"] if "/activity-leases/" in p]
    assert ms[0][0] == "PUT" and ms[-1][0] == "DELETE"
    assert (await m.desktop_url(e["id"], True)).startswith("https://view.instabox.sh")
    m.remove(e["id"])
    assert store.machine(e["id"]) is None and not m.is_cloud(e["id"])


async def test_power_start_drops_stale_ws_on_agent_up_and_falls_back_resume_to_start(mgr):
    m, store, state, dropped = mgr
    e = await m.add("c", "ibk_test", "m_1")
    mid = e["id"]
    await m._jobs[mid]

    # 1) Paused VM resumes from RAM -> ensure prints AGENT_UP, yet stale WS MUST be dropped & 900s lease acquired
    state["vm"] = "suspended"
    state["ensure_out"] = "AGENT_UP"
    state["calls"].clear()
    dropped.clear()
    await m.power(mid, "start")
    assert mid in dropped
    assert state.get("last_lease_ttl") == 900
    assert any(p.endswith("/resume") for _, p, _ in state["calls"])

    # 2) If /resume fails with 409 because VM actually transitioned to stopped, automatically falls back to /start
    state["vm"] = "paused"
    state["fail_resume"] = True
    state["after_fail_resume"] = "stopped"
    state["calls"].clear()
    dropped.clear()
    await m.power(mid, "start")
    paths = [p for _, p, _ in state["calls"]]
    assert any(p.endswith("/resume") for p in paths) and any(p.endswith("/start") for p in paths)
    assert mid in dropped


async def test_restart_and_desktop_url_start_stopped_instabox_desktop(mgr):
    m, store, state, dropped = mgr
    e = await m.add("d", "ibk_test", "m_1")
    mid = e["id"]
    await m._jobs[mid]

    # Cold restart stops the VM and kills Xvnc desktop; wake must restart desktop before ensure
    state["calls"].clear()
    state["desktop_actions"] = []
    await m.power(mid, "restart")
    assert "status" in state["desktop_actions"] and "start" in state["desktop_actions"]
    assert state["desktop_running"] is True
    paths = [p for _, p, _ in state["calls"]]
    assert paths.index("/v1/machines/m_1/desktop") < paths.index("/v1/machines/m_1/exec")

    # Opening desktop_url when desktop is down also auto-starts it before requesting stream URL
    state["desktop_running"] = False
    state["desktop_actions"] = []
    u = await m.desktop_url(mid, True)
    assert u.startswith("https://view.instabox.sh")
    assert state["desktop_actions"] == ["status", "start"]
    assert state["desktop_running"] is True


async def test_cloud_exec_cmd_tracks_cwd_and_rejects_stopped(mgr):
    m, store, state, dropped = mgr
    from aiw_api.cloud import CloudError
    e = await m.add("term", "ibk_test", "m_1")
    mid = e["id"]
    await m._jobs[mid]

    r = await m.exec_cmd(mid, "echo hi", cwd="/tmp")
    assert r["ok"] is True and r["stdout"] == "hello-term" and r["cwd"] == "/home/user/work" and r["exit_code"] == 0 and r["via"] == "instabox"

    state["vm"] = "stopped"
    m._state_cache.pop(mid, None)
    with pytest.raises(CloudError):
        await m.exec_cmd(mid, "ls")
