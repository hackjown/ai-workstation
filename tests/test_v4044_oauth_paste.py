"""v4.0.44: finish an OAuth connection by pasting the loopback callback address (no SSH tunnel)."""
from urllib.parse import urlencode

from aiw_api.oauth.routes import parse_pasted_callback
from test_v3927_connectors import MCP, app, client, fake  # noqa: F401  (fixtures)


def test_parse_pasted_callback_forms():
    u = "http://127.0.0.1:8000/api/oauth/callback?state=S1&code=C%2F1&scope=x"
    assert parse_pasted_callback(u) == {"state": "S1", "code": "C/1"}
    assert parse_pasted_callback("  打不开的页面：" + u + "  ") == {"state": "S1", "code": "C/1"}
    assert parse_pasted_callback("?state=S2&code=C2") == {"state": "S2", "code": "C2"}
    assert parse_pasted_callback("state=S3&error=access_denied")["error"] == "access_denied"
    assert parse_pasted_callback("hello") == {}


async def test_paste_completes_connection_and_is_single_use(app, fake):  # noqa: F811
    async with client(app) as c:
        r = (await c.post("/api/connections", json={"type": "mcp", "url": MCP, "name": "Fake"})).json()
        state, code = fake.consent(r["authorize_url"])
        pasted = r["redirect_uri"] + "?" + urlencode({"state": state, "code": code})
        out = await c.post("/api/oauth/callback-paste", json={"url": pasted})
        assert out.status_code == 200 and out.json()["ok"] and out.json()["id"] == r["id"]
        again = await c.post("/api/oauth/callback-paste", json={"url": pasted})
        assert again.status_code == 400
        conn = next(x for x in (await c.get("/api/connections")).json()["connections"] if x["id"] == r["id"])
        assert conn["status"] == "ok" and conn["has_token"]
        bad = await c.post("/api/oauth/callback-paste", json={"url": "随便一段字"})
        assert bad.status_code == 400 and "code=" in bad.json()["detail"]


async def test_paste_needs_api_token(app):  # noqa: F811
    import httpx
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/oauth/callback-paste", json={"url": "?state=x&code=y"})
        assert r.status_code in (401, 403)
