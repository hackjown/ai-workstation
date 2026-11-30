"""v4.0.4: Meta Muse's first message of a session failed with
「（这一轮没完成：server rejected WebSocket connection: HTTP 502）」 because the Noise gateway answers 502 while the
user's cloud VM is still waking. The engine now retries the WS open + Noise handshake (before any message byte is sent)
with backoff, never sends the user's message twice, does not retry 401/403, surfaces a friendly error after the last
attempt, and pre-warms the VM when the Muse chat is opened."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from http import HTTPStatus

import httpx
import pytest

from aiw_api import bots as B
from aiw_api.cloud_auth import CloudAuthStore
from aiw_api.crypto import SecretBox
from aiw_api.muse_engine import (
    MuseEngine,
    PbWriter,
    SymmetricState,
    _classify_ws_error,
    _dh,
    _gen_x25519,
    pb_decode,
    pb_get,
)
from aiw_api.store import Store


def _control_plane(calls: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        calls[p] = calls.get(p, 0) + 1
        if p == "/api/hatch/vm/wake":
            return httpx.Response(200, json={"ok": True})
        if p == "/api/hatch/lease-vm":
            return httpx.Response(200, json={"status": "assigned", "vmId": "vm-abc", "vmName": "vm-abc",
                                             "gatewayUrl": "wss://vm-abc.metaaivm.com/"})
        if p == "/api/hatch/token":
            return httpx.Response(200, json={"token": f"tok-{calls[p]}", "notary_token": "n"})
        return httpx.Response(404, json={})
    return httpx.MockTransport(handler)


class FakeMuseGateway:
    """Local WS server: rejects the first `reject` handshakes with `status`, then speaks Noise_XX + chat frames."""

    def __init__(self, reject: int = 1, status: int = 502):
        self.reject = reject
        self.status = status
        self.handshakes = 0
        self.accepted = 0
        self.paths: list[str] = []
        self.server = None
        self.url = ""

    async def __aenter__(self):
        from websockets.asyncio.server import serve

        async def process_request(connection, request):
            self.handshakes += 1
            if self.handshakes <= self.reject:
                return connection.respond(HTTPStatus(self.status), "vm waking\n")
            return None

        self.server = await serve(self._handler, "127.0.0.1", 0, process_request=process_request)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/v1/noise"
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    async def _handler(self, ws):
        self.accepted += 1
        ss = SymmetricState()
        s_priv, s_pub = _gen_x25519()
        e_priv, e_pub = _gen_x25519()
        m1 = await ws.recv()
        ie = m1[:32]
        ss.mix_hash(ie)
        ss.decrypt_and_hash(m1[32:])
        ss.mix_hash(e_pub)
        ss.mix_key(_dh(e_priv, ie))
        c_rs = ss.encrypt_and_hash(s_pub)
        ss.mix_key(_dh(s_priv, ie))
        await ws.send(e_pub + c_rs + ss.encrypt_and_hash(b"attest"))
        m3 = await ws.recv()
        i_s = ss.decrypt_and_hash(m3[:48])
        ss.mix_key(_dh(e_priv, i_s))
        ss.decrypt_and_hash(m3[48:])
        recv_cs, send_cs = ss.split()

        def out(sid: int, body: bytes, status: int = 200, end: bool = False) -> bytes:
            resp = PbWriter().uint(1, status).bytes(3, body).bool(4, end).finish()
            sf = PbWriter().uint(1, sid).bytes(3, resp).finish()
            sr = PbWriter().bytes(1, sf).finish()
            nf = PbWriter().uint(1, 9).uint(2, 0).uint(3, 1).bytes(4, sr).finish()
            return send_cs.encrypt_with_ad(b"", nf)

        sub_sid = 0
        try:
            async for raw in ws:
                nf = pb_decode(recv_cs.decrypt_with_ad(b"", raw))
                sr = pb_decode((pb_get(nf, 4) or {})["bytes"])
                sf = pb_decode((pb_get(sr, 2) or {})["bytes"])
                sid = int((pb_get(sf, 1) or {}).get("int") or 0)
                app = pb_decode((pb_get(sf, 2) or {})["bytes"])
                path = (pb_get(app, 2) or {})["bytes"].decode()
                self.paths.append(path)
                if path.startswith("/chat/history"):
                    await ws.send(out(sid, b'{"result":{"messages":[]}}', end=True))
                elif path == "/chat/subscribe":
                    sub_sid = sid
                elif path == "/chat/stream":
                    await ws.send(out(sid, b'{"session_id":"s-1"}\n'))
                    lines = [
                        {"type": "event", "event": "delta.message_done",
                         "payload": {"message_id": "m1", "text": "pong", "session_id": "s-1"}},
                        {"type": "event", "event": "agent.status",
                         "payload": {"activity_code": "idle", "session_id": "s-1"}},
                    ]
                    await ws.send(out(sub_sid, "".join(json.dumps(x) + "\n" for x in lines).encode()))
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture
def engine(tmp_path):
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ.pop(k, None)
    store = Store(str(tmp_path / "aiw.db"))
    auth = CloudAuthStore(store, SecretBox(store, str(tmp_path)))
    auth.save("muse", {"cookie_header": "c_user=1; xs=2"})
    calls: dict = {}
    eng = MuseEngine(auth, transport=_control_plane(calls))
    eng.ws_retry_delays = (0.05, 0.1, 0.2)
    eng.calls = calls
    return eng


async def _turn(eng: MuseEngine, text: str = "ping") -> dict:
    st = await eng.start("cloud", {"session": ""}, text)
    assert st["ok"]
    for _ in range(40):
        r = await eng.wait("cloud", st["job"], 0, seconds=2)
        if r["status"] != "running":
            return r
    raise AssertionError("turn never finished")


async def test_first_handshake_502_then_message_delivered_once(engine, caplog):
    caplog.set_level(logging.INFO, logger="aiw.muse")
    async with FakeMuseGateway(reject=1, status=502) as gw:
        engine.noise_url = gw.url
        r = await _turn(engine)
    assert r["status"] == "turn_done", r
    assert r["response"] == "pong"
    assert gw.handshakes == 2 and gw.accepted == 1
    assert gw.paths.count("/chat/stream") == 1          # never sent twice
    assert engine.calls["/api/hatch/token"] == 2         # fresh token per attempt
    assert engine.calls["/api/hatch/vm/wake"] == 2       # VM re-woken before the retry
    assert any("attempt 1 failed" in m for m in caplog.messages)
    assert any("connected on attempt 2" in m for m in caplog.messages)


async def test_all_attempts_fail_friendly_error(engine):
    async with FakeMuseGateway(reject=99, status=502) as gw:
        engine.noise_url = gw.url
        r = await _turn(engine)
    assert r["status"] == "turn_failed"
    assert gw.handshakes == 4 and gw.accepted == 0
    assert "HTTP 502" in r["error"] and "已重试 4 次" in r["error"] and "稍后再发一次" in r["error"]
    assert "server rejected" not in r["error"]
    assert not gw.paths
    assert B.turn_text(r, "muse").startswith("（这一轮没完成：Muse 云端电脑没连上")


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_rejection_not_retried(engine, status):
    async with FakeMuseGateway(reject=99, status=status) as gw:
        engine.noise_url = gw.url
        r = await _turn(engine)
    assert r["status"] == "turn_failed" and r.get("auth_error") is True
    assert gw.handshakes == 1
    assert f"HTTP {status}" in r["error"]


async def test_other_4xx_not_retried(engine):
    async with FakeMuseGateway(reject=99, status=404) as gw:
        engine.noise_url = gw.url
        r = await _turn(engine)
    assert r["status"] == "turn_failed" and gw.handshakes == 1


async def test_injected_connector_reset_then_ok_no_duplicate_send(engine):
    """Connection reset / timeout before the handshake counts as transient; the real socket is reused afterwards."""
    from websockets.asyncio.client import connect

    async with FakeMuseGateway(reject=0) as gw:
        engine.noise_url = gw.url
        n = {"i": 0}

        async def flaky(url):
            n["i"] += 1
            if n["i"] == 1:
                raise ConnectionResetError("reset by peer")
            if n["i"] == 2:
                raise asyncio.TimeoutError()
            return await connect(url)

        engine.ws_connect = flaky
        r = await _turn(engine)
    assert r["status"] == "turn_done" and r["response"] == "pong"
    assert n["i"] == 3 and gw.paths.count("/chat/stream") == 1


def test_classify():
    assert _classify_ws_error(ConnectionResetError())[0] == "transient"
    assert _classify_ws_error(asyncio.TimeoutError())[0] == "transient"
    assert _classify_ws_error(RuntimeError("x"))[0] == "fatal"


async def test_prewarm_throttled_and_wakes_vm(engine):
    assert await engine.prewarm() is True
    assert engine.calls["/api/hatch/vm/wake"] == 1 and engine.calls["/api/hatch/lease-vm"] == 1
    assert await engine.prewarm() is False                # throttled
    engine._warm_at = 0
    engine.prewarm_soon()
    await engine._warm_task
    assert engine.calls["/api/hatch/vm/wake"] == 2
