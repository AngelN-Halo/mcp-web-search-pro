import asyncio
import json
import secrets

import httpx
import pytest

import providers as pv
import server


@pytest.fixture
def config(monkeypatch, tmp_path):
    monkeypatch.setenv("ADMIN_TOKEN", secrets.token_hex(32))
    monkeypatch.setenv("VAULT_KEY", secrets.token_hex(32))
    monkeypatch.setenv("PROVIDER_DB", str(tmp_path / "store.db"))
    monkeypatch.setattr(server, "MCP_API_KEY", "mcp-only")
    monkeypatch.setattr(server, "EXA_API_KEY", "fixture-env")
    monkeypatch.setattr(server, "TAVILY_API_KEY", "")
    return {"Authorization": "Bearer " + pv.os.environ["ADMIN_TOKEN"]}


def test_provider_controls(config, tmp_path, monkeypatch):
    async def run():
        api = "/admin/api"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.McpApp()),
            base_url="http://localhost",
        ) as client:
            assert (await client.get(api)).status_code == 401
            assert (
                await client.get(api, headers={"Authorization": "Bearer mcp-only"})
            ).status_code == 401
            client.headers.update(config)
            value = secrets.token_hex(24)
            saved = await client.post(
                api, json={"action": "save", "provider": "exa", "key": value}
            )
            assert saved.json()["exa"] == "Saved" and value not in saved.text
            assert value.encode() not in (tmp_path / "store.db").read_bytes()
            assert pv.resolve({}, server._defaults())["exa"] == value
            assert (
                pv.resolve({"x-exa-api-key": "client-only"}, server._defaults())["exa"]
                == "client-only"
            )
            assert pv.resolve({}, server._defaults())["exa"] == value
            assert (
                await client.post(
                    api, json={"action": "save", "provider": "exa", "key": "bad key"}
                )
            ).status_code == 400
            assert (
                await client.post(api, json={"action": "clear", "provider": "exa"})
            ).json()["exa"] == "Environment"
            assert pv.resolve({}, server._defaults())["exa"] == "fixture-env"
            assert (
                await client.post(
                    api,
                    json={"action": "settings", "allow": False, "default": "searxng"},
                )
            ).status_code == 200
            with pytest.raises(ValueError):
                pv.resolve({"x-exa-api-key": "blocked"}, server._defaults())

    asyncio.run(run())


@pytest.mark.parametrize("missing", ["ADMIN_TOKEN", "VAULT_KEY"])
def test_partial_admin_setup_preserves_fallback(config, monkeypatch, missing):
    monkeypatch.delenv(missing)
    assert not pv.configured()
    assert pv.resolve({}, server._defaults())["exa"] == "fixture-env"


def test_explicit_provider_and_quota_fallback(config, monkeypatch):
    async def free(*args):
        return [], []

    monkeypatch.setattr(server, "_retrieve_property_raw", free)
    monkeypatch.setattr(server, "property_cache", server.TTLCache(600))
    state = dict(pv.resolve({}, server._defaults()), default="searxng", limit=1)
    token = pv.current.set(state)
    try:
        pv.reserve("exa")
        for args, expected in [
            ({}, "searxng"),
            ({"provider": "auto"}, "auto"),
            ({"provider": " AUTO "}, "auto"),
            ({"provider": "exa"}, "exa"),
        ]:
            args.update(location="Sampleton, TX", target_price=500000)
            data = asyncio.run(server._handle_property_search(args))
            meta = json.loads(data[0].text)["meta"]
            assert meta["provider_requested"] == expected
            assert meta["provider_used"] == "searxng"
    finally:
        pv.current.reset(token)


def test_concurrent_client_isolation(config, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from starlette.testclient import TestClient

    monkeypatch.setattr(server, "RERANKER_PRELOAD", False)
    monkeypatch.setattr(server, "property_cache", server.TTLCache(600))
    calls = []

    async def retrieve(*args):
        before = server._credentials()["exa"]
        await asyncio.sleep(0.03)
        assert before == server._credentials()["exa"]
        calls.append(before)
        return [
            {
                "title": "123 Main St, Sampleton, TX 00001 - $500,000",
                "url": "https://www.zillow.com/homedetails/123-Main-St/123_zpid/",
                "snippet": "123 Main St, Sampleton, TX 00001 $500,000 3 beds 2 baths for sale",
            }
        ]

    async def unexpected(*args):
        raise AssertionError("unexpected fallback")

    monkeypatch.setattr(server, "_retrieve_property_exa", retrieve)
    monkeypatch.setattr(server, "_retrieve_property_raw", unexpected)
    with TestClient(server.McpApp()) as client:

        def search(index):
            headers = {
                "Authorization": "Bearer mcp-only",
                "Accept": "application/json, text/event-stream",
            }
            if index:
                headers["X-Exa-API-Key"] = "request-" + str(index)
            response = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": index + 10,
                    "method": "tools/call",
                    "params": {
                        "name": "property_search",
                        "arguments": {
                            "provider": "exa",
                            "location": "Sampleton, TX",
                            "target_price": 500000,
                            "max_results": 1,
                        },
                    },
                },
            )
            assert (
                "request-" not in response.text and "fixture-env" not in response.text
            )
            return json.loads(response.json()["result"]["content"][0]["text"])["meta"][
                "cache_hit"
            ]

        with ThreadPoolExecutor(2) as pool:
            assert list(pool.map(search, [1, 2])) == [False, False]
        assert search(1) is True
        assert search(0) is False
        assert sorted(calls) == ["fixture-env", "request-1", "request-2"]


def test_limit_and_temporary_test_key(config, monkeypatch):
    async def verify(name, key):
        return name == "tavily" and key == "temporary"

    monkeypatch.setattr(pv, "check", verify)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.McpApp()),
            base_url="http://localhost",
            headers=config,
        ) as client:
            await client.post(
                "/admin/api",
                json={
                    "action": "settings",
                    "allow": True,
                    "default": "auto",
                    "limit": 1,
                },
            )
            params = {"action": "test", "provider": "tavily", "key": "temporary"}
            result = (await client.post("/admin/api", json=params)).json()
            assert result["verified"] and result["tavily"] == "Not configured"
            assert result["calls"]["tavily"] == 1
            assert (await client.post("/admin/api", json=params)).status_code == 429

    asyncio.run(run())
