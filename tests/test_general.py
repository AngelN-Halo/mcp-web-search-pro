import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo
import json
from collections import Counter

import httpx
import pytest
import providers as pv
import server


@pytest.fixture
def route(monkeypatch):
    monkeypatch.delenv("VAULT_KEY", raising=False)
    monkeypatch.setattr(server, "search_cache", server.TTLCache(600))
    monkeypatch.setattr(server, "RERANKER_ENABLED", False)
    monkeypatch.setattr(server, "LLM_MODEL", "")
    calls = []
    fail = set()
    seen = []
    state = dict(exa="", tavily="", general="auto")

    async def respond(req):
        name = {"api.exa.ai": "exa", "api.tavily.com": "tavily"}.get(
            req.url.host, "searxng"
        )
        calls.append(name)
        seen.append(req)
        if name in fail:
            return httpx.Response(429, text="not for clients")
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Fixture",
                        "url": f"https://{name}.example.org/doc",
                        "content": "Useful source text",
                        "highlights": ["Useful source text"],
                    }
                ]
            },
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(respond), **kw),
    )

    def search(q, **args):
        token = pv.current.set(state.copy())
        try:
            return json.loads(
                asyncio.run(server._handle_search({"query": q, **args}))[0].text
            )
        finally:
            pv.current.reset(token)

    return state, calls, fail, seen, search


def test_rotation_on_misses_only(route):
    keys, calls, _, seen, search = route
    assert search("a")["meta"]["backend"] == "searxng"
    keys.update(exa="test-a", tavily="test-b")
    assert search("a")["meta"]["backend"] in ("exa", "tavily")
    assert search("a")["meta"]["cache_hit"]
    search("b")
    assert Counter(calls) == Counter(["searxng", "exa", "tavily"])
    for req in seen[1:]:
        if req.url.host == "api.exa.ai":
            assert (
                req.headers["x-api-key"] == "test-a"
                and "authorization" not in req.headers
            )
        else:
            assert (
                req.headers["authorization"] == "Bearer test-b"
                and "x-api-key" not in req.headers
            )
    assert not search("a", provider="searxng")["meta"]["cache_hit"]
    assert calls[-1] == "searxng"


@pytest.mark.parametrize("name", ["exa", "tavily"])
def test_single_key_and_fallback(route, name):
    keys, calls, fail, _, search = route
    keys[name] = "client-only"
    assert search("a")["meta"]["backend"] == name
    fail.add(name)
    keys[name] = "changed"
    result = search("a")
    assert calls == [name, name, "searxng"] and result["meta"]["backend"] == "searxng"
    assert "changed" not in str(result) and "not for clients" not in str(result)


def test_filtered_results_and_free_first(route):
    keys, calls, fail, _, search = route
    keys.update(exa="test", tavily="test")
    search("one", provider="exa", include_domains=["tavily.example.org"])
    assert calls == ["exa", "tavily"]
    assert search("two", provider="free_first")["meta"]["backend"] == "searxng"
    fail.add("searxng")
    assert search("three", provider="free_first")["meta"]["backend"] in (
        "exa",
        "tavily",
    )
    fail.update(["exa", "tavily"])
    assert not search("four")["results"]
    fail.clear()
    assert search("four")["results"]


def test_free_text_fallback(route, monkeypatch):
    async def enrich(item, *args):
        return item

    monkeypatch.setattr(server, "_enrich_search_result", enrich)
    result = route[-1]("demo", include_answer=True)
    assert result["meta"]["answer_type"] == "extractive"
    assert "Useful source text" in result["answer"] and "[1]" in result["answer"]


def test_blank_headers_and_equal_rotation(route):
    state, calls, _, _, search = route
    state.update(
        pv.resolve(
            {"x-exa-api-key": "   ", "x-tavily-api-key": ""}, dict(exa="", tavily="")
        )
    )
    assert search("blank")["meta"]["backend"] == "searxng"
    state.update(exa="first", tavily="second", general="balanced")
    results = [search(str(n))["meta"]["backend"] for n in range(6)]
    assert Counter(results) == {"exa": 2, "tavily": 2, "searxng": 2}


def test_legacy_topic_and_safe_search(route):
    state, calls, _, seen, search = route
    state.update(exa="a", tavily="b")
    for name in ("exa", "tavily"):
        search("release", provider=name, topic="news", time_range="week")
    assert "category" not in json.loads(seen[0].content)
    assert "startPublishedDate" in json.loads(seen[0].content)
    assert json.loads(seen[1].content)["time_range"] == "week"
    assert (
        search("release", provider="exa", safe_search=2)["meta"]["backend"] == "searxng"
    )
    assert search("release", language="fr")["meta"]["backend"] == "searxng"


def test_quota_falls_through(route, monkeypatch):
    keys, calls, _, _, search = route
    keys.update(exa="a", tavily="b")

    def reserve(name):
        if name == "exa":
            raise RuntimeError("Daily request limit reached")

    monkeypatch.setattr(pv, "reserve", reserve)
    result = search("demo", provider="exa")
    assert calls == ["tavily"]
    assert result["meta"]["attempted"] == ["exa", "tavily"]


def test_research_uses_general_route(route, monkeypatch):
    keys, calls, _, _, _ = route
    keys.update(exa="a", tavily="b")

    async def fetch(url, *args):
        return {"url": url, "title": "Test", "content": "Evidence from the source."}

    monkeypatch.setattr(server, "_fetch_document", fetch)
    token = pv.current.set(keys)
    try:
        result = json.loads(
            asyncio.run(
                server._handle_research(
                    dict(
                        query="demo",
                        max_depth=0,
                        search_depth="basic",
                        provider="tavily",
                        include_answer=True,
                    )
                )
            )[0].text
        )
    finally:
        pv.current.reset(token)
    assert result["meta"]["backend"] == "tavily" and calls == ["tavily"]
    assert "Evidence from the source." in result["answer"]


def test_empty_result_no_invention(route):
    keys, _, fail, _, search = route
    fail.add("searxng")
    result = search("is there proof?", include_answer=True)
    assert (
        not result["results"]
        and result["answer"] is None
        and result["meta"]["backend"] is None
    )


def test_local_clock(monkeypatch):
    monkeypatch.setenv("SEARCH_TIMEZONE", "America/Chicago")
    tools = asyncio.run(server.list_tools())
    assert "get_current_datetime" in [t.name for t in tools]
    now = json.loads(asyncio.run(server.call_tool("get_current_datetime", {}))[0].text)
    assert (
        now["current_date"]
        == datetime.now(ZoneInfo("America/Chicago")).date().isoformat()
    )


def test_fresh(monkeypatch):
    seen = []

    async def retrieve(queries, *args, **kw):
        seen.extend(queries)
        return [], []

    monkeypatch.setattr(server, "_retrieve_candidates", retrieve)
    result = json.loads(
        asyncio.run(
            server.call_tool("web_search", {"query": "latest iOS version 2024 iOS 18"})
        )[0].text
    )
    assert len(seen) == 2 and "2024" not in seen[1] and "18" not in seen[1]
    assert result["search_context"]["freshness_requested"]
    for q in [
        "latest iOS version as of 2024",
        "latest iOS version in 2024",
        "history of iOS 18",
        "latest iOS 18 security update",
    ]:
        assert not server._companion(q)


def test_no_categories(monkeypatch):
    monkeypatch.setattr(server, "EXA_API_KEY", "")
    monkeypatch.setattr(server, "TAVILY_API_KEY", "")
    monkeypatch.delenv("VAULT_KEY", raising=False)
    tools = asyncio.run(server.list_tools())
    for tool in tools:
        if tool.name in ("web_search", "web_research"):
            assert "topic" not in tool.inputSchema["properties"]
    seen = []

    async def capture(query, page, topic, *args):
        seen.append(topic)
        return []

    monkeypatch.setattr(server, "_searx_page", capture)
    for name in ("web_search", "web_research"):
        seen.clear()
        result = asyncio.run(
            server.call_tool(
                name, dict(query="test " + name, topic="it", search_depth="basic")
            )
        )
        assert seen == ["general"]
        assert "topic" not in json.loads(result[0].text)


def test_same_request_id_isolated(monkeypatch):
    from starlette.testclient import TestClient
    from concurrent.futures import ThreadPoolExecutor
    import threading

    monkeypatch.setattr(server, "MCP_API_KEY", "test-local")
    monkeypatch.setattr(server, "RERANKER_PRELOAD", False)
    started = threading.Event()

    async def slow(args):
        started.set()
        await asyncio.sleep(0.2)
        return server._json_content({"ok": True})

    monkeypatch.setattr(server, "_handle_search", slow)
    with TestClient(server.McpApp()) as client:

        def request(method, params):
            return client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": "Bearer test-local",
                },
                json=dict(jsonrpc="2.0", id=1, method=method, params=params),
            ).json()["result"]

        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(
                request,
                "tools/call",
                dict(name="web_search", arguments={"query": "hello"}),
            )
            assert started.wait(2)
            assert len(request("tools/list", {})["tools"]) >= 9
            assert json.loads(first.result()["content"][0]["text"])["ok"]
