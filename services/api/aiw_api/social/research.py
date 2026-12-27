"""Real-time internet research for social content grounding.

Runs focused topic queries across available live web search backends
(Exa MCP -> DeepSeek web tools -> Bing CN fallback) so guides, checklists,
transit routes, venues, and business-hour constraints are grounded in
verifiable real-world details instead of generic LLM filler.
"""
import asyncio
import html
import json
import logging
import re
from urllib.parse import quote_plus

import httpx

log = logging.getLogger("aiw.social.research")

DEFAULT_EXA_URL = "https://mcp.exa.ai/mcp"


def _parse_sse_json(text: str) -> dict:
    """Extract the last JSON-RPC payload from an SSE or JSON response body."""
    raw = (text or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            return json.loads(raw)
        except Exception:
            return {}
    out: dict = {}
    for line in raw.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload and payload != "[DONE]":
                try:
                    out = json.loads(payload)
                except Exception:
                    pass
    return out


def _parse_exa_blocks(text: str, limit: int = 5) -> list[dict]:
    """Parse Exa MCP `web_search_exa` text output into structured search hits."""
    if not text:
        return []
    blocks = re.split(r"(?m)^(?=Title:\s*)", text.strip())
    hits: list[dict] = []
    for blk in blocks:
        blk = blk.strip()
        if not blk or not blk.startswith("Title:"):
            continue
        tm = re.search(r"^Title:\s*(.+)$", blk, re.M)
        um = re.search(r"^URL:\s*(\S+)$", blk, re.M)
        title = tm.group(1).strip() if tm else ""
        url = um.group(1).strip() if um else ""
        hm = re.search(r"(?:Highlights|Text)\s*:\s*(.*)$", blk, re.S)
        body = hm.group(1).strip() if hm else blk
        body = re.sub(r"\s+", " ", body).strip()
        if title and body:
            hits.append({"title": title[:120], "url": url[:240], "snippet": body[:520]})
        if len(hits) >= limit:
            break
    if not hits and len(text.strip()) >= 40:
        hits.append({"title": "网络检索摘要", "url": "", "snippet": re.sub(r"\s+", " ", text.strip())[:700]})
    return hits


def _exa_endpoint(store) -> tuple[str, dict]:
    """Find configured Exa MCP endpoint in `mcp_servers` KV or fall back to public Exa MCP."""
    if store is not None:
        try:
            servers = store.kv_get("mcp_servers") or []
            if isinstance(servers, list):
                for srv in servers:
                    if isinstance(srv, dict) and (
                        "exa" in str(srv.get("name", "")).lower()
                        or "mcp.exa.ai" in str(srv.get("url", "")).lower()
                    ):
                        u = str(srv.get("url") or "").strip()
                        if u:
                            return u, dict(srv.get("headers") or {})
        except Exception:
            pass
    return DEFAULT_EXA_URL, {}


async def search_exa(query: str, *, url: str = DEFAULT_EXA_URL, headers: dict | None = None,
                     num_results: int = 5, timeout: float = 16.0) -> list[dict]:
    """Query Exa MCP `web_search_exa` via Streamable HTTP JSON-RPC."""
    hdrs = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        **(headers or {}),
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=8.0), follow_redirects=True) as client:
        r1 = await client.post(url, headers=hdrs, json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "aiw-social", "version": "1.0"},
            },
        })
        if not r1.is_success:
            return []
        sid = r1.headers.get("mcp-session-id")
        if sid:
            hdrs["mcp-session-id"] = sid
        r2 = await client.post(url, headers=hdrs, json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "web_search_exa",
                "arguments": {"query": query[:140], "numResults": max(1, min(8, int(num_results)))},
            },
        })
        if not r2.is_success:
            return []
        obj = _parse_sse_json(r2.text)
        content = (obj.get("result") or {}).get("content") or []
        txt = "\n".join(str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("type") == "text")
        return _parse_exa_blocks(txt, limit=num_results)


async def search_bing_fallback(query: str, *, num_results: int = 4, timeout: float = 10.0) -> list[dict]:
    """Lightweight HTML snippet fallback if Exa and DeepSeek search are unavailable."""
    url = f"https://cn.bing.com/search?q={quote_plus(query[:120])}&setlang=zh-CN"
    hdrs = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=6.0), follow_redirects=True, headers=hdrs) as client:
        r = await client.get(url)
        if not r.is_success:
            return []
        body = r.text
    hits: list[dict] = []
    for m in re.finditer(r'<li class="b_algo"[^>]*>(.*?)</li>', body, re.S):
        blk = m.group(1)
        tm = re.search(r'<h2[^>]*>.*?<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not tm:
            continue
        href, raw_t = tm.group(1), tm.group(2)
        title = html.unescape(re.sub(r"<[^>]+>", "", raw_t)).strip()
        sm = re.search(r'<div class="b_caption"[^>]*>(.*?)</div>', blk, re.S)
        raw_s = re.sub(r"<cite[^>]*>.*?</cite>", "", sm.group(1) if sm else blk, flags=re.S)
        snip = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw_s))).strip()
        if title and snip:
            hits.append({"title": title[:120], "url": href[:240], "snippet": snip[:320]})
        if len(hits) >= num_results:
            break
    return hits


async def search_web(store, secrets, query: str, num_results: int = 5) -> list[dict]:
    """Search the live internet with automatic fallback across Exa MCP -> dsweb -> Bing."""
    q = re.sub(r"\s+", " ", str(query or "")).strip()[:140]
    if not q:
        return []
    # Tier 1: Exa MCP (high-signal structured Chinese & English highlights)
    exa_url, exa_hdrs = _exa_endpoint(store)
    try:
        hits = await search_exa(q, url=exa_url, headers=exa_hdrs, num_results=num_results)
        if hits:
            return hits
    except Exception as e:
        log.debug("social research exa failed (%s): %s", q[:40], type(e).__name__)

    # Tier 2: DeepSeek official web tools if configured & supported
    if store is not None and secrets is not None:
        try:
            from .. import dsweb
            if dsweb.resolve_key(store, secrets):
                rows = await dsweb.search(store, secrets, q, count=num_results, origin="social")
                hits = [
                    {
                        "title": str(r.get("title") or "")[:120],
                        "url": str(r.get("url") or "")[:240],
                        "snippet": str(r.get("summary") or r.get("snippet") or "")[:500],
                    }
                    for r in (rows or [])
                    if (r.get("title") or r.get("summary") or r.get("snippet"))
                ]
                if hits:
                    return hits[:num_results]
        except Exception as e:
            log.debug("social research dsweb skipped (%s): %s", q[:40], type(e).__name__)

    # Tier 3: Bing CN fallback
    try:
        return await search_bing_fallback(q, num_results=min(4, num_results))
    except Exception as e:
        log.debug("social research bing fallback failed (%s): %s", q[:40], type(e).__name__)
        return []


async def plan_queries(llm, topic: str, platform: str, persona: str = "") -> list[str]:
    """Ask the LLM to break a topic into 3-4 concrete, real-world search queries
    (routes, boarding spots, venues, comparisons, hours/pitfalls)."""
    clean_topic = re.sub(r"\s+", " ", str(topic or "")).strip()
    if not clean_topic:
        return []
    system = (
        "你是中文内容调研员。针对用户要写的自媒体选题，拆解出 3 到 4 个精准的互联网搜索词，"
        "专门用来查证**具体可落地的实操细节**——例如：多路线方案对比（直飞 vs 中转/口岸过关）、"
        "具体乘车位置/站台/票价/耗时、高性价比区域与酒店/机构具体名称及特点、"
        "办事或机构营业时间（如工作日与周末差异）以及常见真实避坑点。\n"
        '仅输出 JSON 对象 {"queries":["搜索词1","搜索词2","搜索词3"]}，每个搜索词 8-28 字，不要解释。'
    )
    prompt = json.dumps({"选题": clean_topic, "平台": platform, "账号定位": (persona or "")[:300]}, ensure_ascii=False)
    queries: list[str] = []
    try:
        raw = await asyncio.wait_for(llm("chat").complete(system, prompt, 360), 15)
        obj = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        for q in (obj.get("queries") or []):
            qs = re.sub(r"\s+", " ", str(q or "")).strip()
            if len(qs) >= 4 and qs not in queries:
                queries.append(qs[:60])
            if len(queries) >= 4:
                break
    except Exception:
        pass
    if not queries:
        queries = [
            f"{clean_topic} 详细攻略 具体路线 位置 避坑",
            f"{clean_topic} 方案对比 性价比 营业时间 注意事项",
        ]
    return queries[:4]


async def research_topic(llm, store, secrets, topic: str, platform: str,
                         persona: str = "", existing_source: str = "") -> dict:
    """Plan queries and gather live web facts for `topic`. Never raises on network outage."""
    clean_topic = re.sub(r"\s+", " ", str(topic or "")).strip()
    if not clean_topic:
        return {"summary": "", "queries": [], "sources": []}
    queries = await plan_queries(llm, clean_topic, platform, persona)
    if not queries:
        return {"summary": "", "queries": [], "sources": []}

    async def _one(q: str) -> tuple[str, list[dict]]:
        try:
            return q, await asyncio.wait_for(search_web(store, secrets, q, num_results=4), 18)
        except Exception:
            return q, []

    results = await asyncio.gather(*(_one(q) for q in queries))
    sections: list[str] = []
    seen_urls: set[str] = set()
    sources: list[str] = []
    for q, hits in results:
        if not hits:
            continue
        lines = [f"【检索维度：{q}】"]
        for h in hits:
            u = h.get("url") or ""
            if u and u in seen_urls:
                continue
            if u:
                seen_urls.add(u)
                sources.append(f"{h.get('title') or ''} ({u})")
            lines.append(f"- {h.get('title') or ''}：{h.get('snippet') or ''}")
        if len(lines) > 1:
            sections.append("\n".join(lines))

    summary = "\n\n".join(sections)
    if len(summary) > 6500:
        summary = summary[:6500].rsplit("\n", 1)[0]
    log.info("social research topic=%r queries=%d hits_chars=%d", clean_topic[:40], len(queries), len(summary))
    return {"summary": summary, "queries": queries, "sources": sources[:12]}
