import asyncio
import json

import pytest

import server


def test_normalize_url_removes_tracking_and_fragment():
    value = server._normalize_url("HTTPS://Example.com:443/a/?utm_source=x&b=2&fbclid=y#part")
    assert value == "https://example.com/a?b=2"


def test_dedupe_ignores_scheme_www_and_trailing_slash():
    first = server._dedupe_key("https://www.example.com/docs/")
    second = server._dedupe_key("http://example.com/docs")
    assert first == second


def test_domain_matching_includes_subdomains_only():
    assert server._domain_matches("docs.example.com", ["example.com"])
    assert not server._domain_matches("notexample.com", ["example.com"])


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.5", "172.21.0.10", "192.168.1.1", "169.254.1.1", "::1", "fc00::1"],
)
def test_private_addresses_are_forbidden(address):
    assert server._is_forbidden_ip(address)


@pytest.mark.parametrize("address", ["1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(address):
    assert not server._is_forbidden_ip(address)


def test_chunking_preserves_content_and_caps_chunks():
    text = "\n\n".join([f"Paragraph {index}. " + ("word " * 80) for index in range(10)])
    chunks = server._chunk_text(text, target_chars=500, overlap_chars=50)
    assert len(chunks) > 1
    assert all(len(chunk) <= 1000 for chunk in chunks)
    assert "Paragraph 0" in chunks[0]


def test_reader_like_html_extracts_article_fields_and_lead_image():
    html = """
    <html><head>
      <title>Fallback title</title>
      <meta property="og:title" content="A useful article">
      <meta property="og:image" content="/images/lead.jpg">
      <meta name="author" content="Ada Example">
    </head><body><article><h1>A useful article</h1>
      <p>This is the main article body with enough meaningful prose for extraction.</p>
      <p>It has another paragraph explaining the subject in useful detail.</p>
    </article></body></html>
    """
    result = server._extract_html(html, "https://example.com/story")
    assert result["title"] == "A useful article"
    assert result["lead_image"] == "https://example.com/images/lead.jpg"
    assert "main article body" in result["content"]
    assert result["access_status"] == "accessible"
    assert result["extraction_method"] == "trafilatura_reader_like"


def test_article_access_detection_reports_paywall_without_bypass():
    html = """
    <html><head><script type="application/ld+json">
    {"@type":"NewsArticle","isAccessibleForFree":false}
    </script></head><body><article><p>Short preview.</p></article>
    <div class="paywall">Subscribe to continue reading</div></body></html>
    """
    status, indicators = server._detect_article_access(html, "Short preview.")
    assert status == "paywalled_or_truncated"
    assert any("not freely accessible" in value for value in indicators)
    assert any("short" in value for value in indicators)


def test_authorized_article_accepts_user_provided_text():
    response = asyncio.run(server._handle_authorized_article({
        "provided_content": "A user-provided article body.",
        "provided_content_type": "text",
        "source_url": "https://example.com/article",
        "title": "Provided article",
        "byline": "Grace Example",
    }))
    payload = json.loads(response[0].text)
    assert payload["title"] == "Provided article"
    assert payload["byline"] == "Grace Example"
    assert payload["access_status"] == "user_provided"
    assert payload["source_url"] == "https://example.com/article"
    assert "does not use archives" in payload["policy"]


def test_authorized_article_requires_exactly_one_input_source():
    with pytest.raises(ValueError, match="exactly one"):
        asyncio.run(server._handle_authorized_article({}))
    with pytest.raises(ValueError, match="exactly one"):
        asyncio.run(server._handle_authorized_article({
            "url": "https://example.com",
            "provided_content": "text",
        }))


def test_crawlable_links_normalize_dedupe_and_skip_assets():
    markdown = """
    [Guide](/guide/?utm_source=test#top)
    [Duplicate](https://example.com/guide)
    [Image](https://example.com/photo.jpg)
    [External](https://docs.example.org/reference)
    """
    assert server._crawlable_links(markdown, "https://example.com/start") == [
        "https://example.com/guide",
        "https://docs.example.org/reference",
    ]


def test_same_site_accepts_subdomains_but_not_lookalikes():
    assert server._same_site("https://docs.example.com/a", "https://example.com/start")
    assert not server._same_site("https://notexample.com/a", "https://example.com/start")


def test_web_research_follows_bounded_same_site_links(monkeypatch):
    async def fake_search(_args):
        return server._json_content({"results": [], "meta": {"warnings": []}})

    async def fake_fetch(url, _timeout):
        if url.endswith("/start"):
            return {
                "url": url,
                "canonical_url": url,
                "title": "Start",
                "content_type": "text/html",
                "content": "Useful root content. [Guide](/guide) [Offsite](https://other.example/page)",
            }
        return {
            "url": url,
            "canonical_url": url,
            "title": "Guide",
            "content_type": "text/html",
            "content": "Detailed guide content.",
        }

    monkeypatch.setattr(server, "_handle_search", fake_search)
    monkeypatch.setattr(server, "_fetch_document", fake_fetch)
    monkeypatch.setattr(
        server,
        "_select_relevant_chunks",
        lambda query, content, count: [{"text": content, "score": 0.8}],
    )
    response = asyncio.run(server._handle_research({
        "query": "useful guide",
        "start_urls": ["https://example.com/start"],
        "max_pages": 3,
        "max_depth": 1,
        "same_domain_only": True,
    }))
    payload = json.loads(response[0].text)
    assert payload["meta"]["pages_crawled"] == 2
    assert {page["url"] for page in payload["results"]} == {
        "https://example.com/start",
        "https://example.com/guide",
    }


def test_url_with_credentials_is_rejected():
    with pytest.raises(ValueError, match="credentials"):
        asyncio.run(server._assert_public_url("https://user:pass@example.com"))


def test_disallowed_port_is_rejected():
    with pytest.raises(ValueError, match="Port 22"):
        asyncio.run(server._assert_public_url("http://example.com:22"))


def test_official_documentation_prior_is_transparent_and_bounded():
    query = "official API documentation"
    assert server._source_quality("https://developers.example.com/docs/api", query) == 1.0
    assert server._source_quality("https://community.example.com/t/api", query) == 0.0
    assert 0.0 <= server._source_quality("https://example.com/blog", query) <= 1.0


def test_query_named_domain_gets_primary_source_prior_but_community_does_not():
    query = "CrowdStrike outage root cause"
    assert server._source_quality("https://crowdstrike.com/report.pdf", query) == 0.9
    assert server._source_quality("https://community.crowdstrike.com/t/report", query) == 0.1


def test_intent_aware_query_expansion():
    assert server._expansion_query("service outage root cause").endswith("official report")
    assert server._expansion_query("widget API usage").endswith("official documentation")
    assert server._expansion_query("Acme quarterly revenue").endswith("official investor relations")


def test_property_price_parser_supports_common_listing_formats():
    text = "Listed at $750,000, previously $775K; nearby estimate $1.2M"
    assert server._extract_property_prices(text) == [750000, 775000, 1200000]


def test_property_address_parser_handles_zillow_title():
    title = "123 Example Dr, Sampleton, TX 00001 | MLS #0000123 | Zillow"
    assert server._extract_property_address(title, "") == "123 Example Dr, Sampleton, TX 00001"
    updated = "123 Example Dr, Sampleton, TX 00001 [Updated 6/27] | Realtor.com"
    assert server._extract_property_address(updated, "") == "123 Example Dr, Sampleton, TX 00001"


def test_property_address_parser_does_not_treat_price_as_street_number():
    snippet = "$800000 10 Acres lot located at Example Rd, Sampleton, TX 00001"
    assert server._extract_property_address("Land for sale", snippet) is None


def test_property_status_rejects_stale_off_market_language_first():
    assert server._property_status("This home is currently not for sale. Previously listed for $750,000") == "off_market"
    assert server._property_status("$750,000 · 4 beds · Active") == "active_or_for_sale"
    assert server._property_status("Listing is pending") == "pending"


def test_parse_property_candidate_extracts_structured_fields():
    raw = {
        "title": "123 Example Dr, Sampleton, TX 00001 | MLS #0000123 | Zillow",
        "url": "https://www.zillow.com/homedetails/123-Example-Dr-Sampleton-TX-00001/000000123_zpid",
        "snippet": "Zillow has photos of this $750000 4 beds, 3 baths, 2,995 sqft single family home. Active.",
        "published_date": "2026-07-03",
    }
    result = server._parse_property_candidate(raw, 750000)
    assert result is not None
    assert result["address"] == "123 Example Dr, Sampleton, TX 00001"
    assert result["price"] == 750000
    assert result["beds"] == 4
    assert result["baths"] == 3
    assert result["sqft"] == 2995
    assert result["property_type"] == "single_family"
    assert result["listing_id"] == "000000123"


def test_property_candidate_requires_address_price_and_detail_page():
    category = {
        "title": "Sampleton TX Homes for Sale - Zillow",
        "url": "https://www.zillow.com/sampleton-tx",
        "snippet": "$750,000 and many more homes",
    }
    assert server._parse_property_candidate(category, 750000) is None


def test_property_deduplication_merges_source_links():
    base = {
        "address": "123 Example Drive, Sampleton, TX 00001",
        "price": 750000,
        "target_price_delta": 0,
        "confidence": 0.8,
        "source_matches": [{"source": "zillow", "url": "https://zillow.example"}],
    }
    duplicate = {
        **base,
        "address": "123 Example Dr, Sampleton, TX 00001",
        "confidence": 0.9,
        "source_matches": [{"source": "realtor", "url": "https://realtor.example"}],
    }
    merged = server._merge_property_candidates([base, duplicate])
    assert len(merged) == 1
    assert len(merged[0]["source_matches"]) == 2
    assert merged[0]["confidence"] == 0.9


def test_property_query_fanout_and_location_matching():
    queries = server._property_search_queries("Sampleton, TX", 750000, ["zillow", "realtor"], 4, 3, "single_family", "pool")
    assert len(queries) == 3
    assert any("zillow.com/homedetails" in query for query in queries)
    assert all("750000" in query for query in queries)
    assert server._location_matches("123 Example Dr, Sampleton, TX 00001", "Sampleton, TX")
    assert not server._location_matches("100 Main St, Othercity, TX 00002", "Sampleton, TX")


def test_property_discovery_query_is_agent_search_friendly():
    query = server._property_discovery_query("Sampleton, TX", 750000, 4, 3, "single_family", "pool")
    assert "distinct detail pages" in query
    assert "$750,000" in query
    assert "exact street address" in query
    assert "at least 4 bedrooms" in query


def test_property_provider_auto_preference(monkeypatch):
    monkeypatch.setattr(server, "EXA_API_KEY", "")
    monkeypatch.setattr(server, "TAVILY_API_KEY", "")
    assert server._configured_property_provider("auto") == "searxng"
    monkeypatch.setattr(server, "TAVILY_API_KEY", "tavily-key")
    assert server._configured_property_provider("auto") == "tavily"
    monkeypatch.setattr(server, "EXA_API_KEY", "exa-key")
    assert server._configured_property_provider("auto") == "balanced"
    assert server._configured_property_provider("exa") == "exa"
    assert server._configured_property_provider("tavily") == "tavily"


def test_provider_result_normalizes_shape():
    result = server._provider_result(
        "123 Example Dr, Sampleton, TX 00001",
        "https://www.zillow.com/homedetails/example/?utm_source=test",
        "$750,000 4 beds 3 baths 2,995 sqft",
        "2026-07-14",
        "exa",
        "property query",
        0.8,
    )
    assert result is not None
    assert result["url"] == "https://www.zillow.com/homedetails/example"
    assert result["engines"] == ["exa"]
    assert result["rrf_score"] == 0.8


# Auto balances requests only when both paid providers are configured. The same
# extraction/filtering/ranking remains in the shared property-search pipeline.
def _property_fixture(address="123 Main St, Sampleton, TX 00001", price=500000):
    return {
        "title": address + f" - ${price:,}",
        "url": "https://www.zillow.com/homedetails/123-Main-St/123_zpid/",
        "snippet": f"{address} ${price:,} 3 beds 2 baths 1,900 sqft for sale",
    }


def test_property_auto_round_robin_and_explicit_override(monkeypatch):
    import itertools
    monkeypatch.setattr(server, "EXA_API_KEY", "exa-key")
    monkeypatch.setattr(server, "TAVILY_API_KEY", "tavily-key")
    monkeypatch.setattr(server, "_property_provider_counter", itertools.count())
    assert server._property_provider_order("auto") == ["exa", "tavily"]
    assert server._property_provider_order("auto") == ["tavily", "exa"]
    assert server._property_provider_order("exa") == ["exa"]
    assert server._property_provider_order("auto") == ["exa", "tavily"]


def test_property_usable_candidate_rejects_category_off_market_and_wrong_city():
    candidate = _property_fixture()
    check = lambda rows: server._has_usable_property_candidates(
        rows, 500000, "Sampleton, TX", True, True, None, None, "any")
    assert check([candidate])
    assert not check([{**candidate, "url": "https://www.zillow.com/sampleton-tx/"}])
    assert not check([_property_fixture("123 Main St, Othercity, TX 00002")])
    assert not check([{**candidate, "snippet": candidate["snippet"] + " sold off-market"}])


@pytest.mark.parametrize("first_failure", ["error", "empty", "unusable"])
def test_auto_retries_other_provider_before_searxng(monkeypatch, first_failure):
    import itertools
    monkeypatch.setattr(server, "EXA_API_KEY", "exa-key")
    monkeypatch.setattr(server, "TAVILY_API_KEY", "tavily-key")
    monkeypatch.setattr(server, "_property_provider_counter", itertools.count())
    monkeypatch.setattr(server, "property_cache", server.TTLCache(600))
    calls = []
    async def exa(*args):
        calls.append("exa")
        if first_failure == "error":
            raise RuntimeError("hidden-credential-not-for-logs")
        if first_failure == "empty":
            return []
        return [{**_property_fixture(), "url": "https://www.zillow.com/sampleton-tx/"}]
    async def tavily(*args):
        calls.append("tavily")
        return [_property_fixture()]
    async def searx(*args):
        calls.append("searxng")
        return [] , []
    monkeypatch.setattr(server, "_retrieve_property_exa", exa)
    monkeypatch.setattr(server, "_retrieve_property_tavily", tavily)
    monkeypatch.setattr(server, "_retrieve_property_raw", searx)
    response = asyncio.run(server._handle_property_search({
        "location": "Sampleton, TX", "target_price": 500000, "max_results": 1}))
    payload = json.loads(response[0].text)
    assert calls == ["exa", "tavily"]
    assert payload["meta"]["provider_used"] == "tavily"
    assert payload["meta"]["provider_first"] == "exa"
    assert len(payload["results"]) == 1
    assert "hidden-credential" not in json.dumps(payload)


def test_auto_alternates_on_uncached_requests_and_reuses_cache(monkeypatch):
    import itertools
    monkeypatch.setattr(server, "EXA_API_KEY", "exa-key")
    monkeypatch.setattr(server, "TAVILY_API_KEY", "tavily-key")
    monkeypatch.setattr(server, "_property_provider_counter", itertools.count())
    monkeypatch.setattr(server, "property_cache", server.TTLCache(600))
    calls = []
    async def exa(*args):
        calls.append("exa")
        return [_property_fixture()]
    async def tavily(*args):
        calls.append("tavily")
        return [_property_fixture()]
    monkeypatch.setattr(server, "_retrieve_property_exa", exa)
    monkeypatch.setattr(server, "_retrieve_property_tavily", tavily)
    request = {"location": "Sampleton, TX", "target_price": 500000, "max_results": 1}
    requests = [request, request, dict(request, strict_location=False), dict(request, include_pending=False)]
    payloads = [json.loads(asyncio.run(server._handle_property_search(r))[0].text) for r in requests]
    assert calls == ["exa", "tavily", "exa"]
    assert [p["meta"]["provider_used"] for p in payloads] == ["exa", "exa", "tavily", "exa"]
    assert [p["meta"]["cache_hit"] for p in payloads] == [False, True, False, False]
    assert payloads[1]["meta"]["provider_first"] == "exa"


def test_auto_exhausts_paid_providers_before_searxng(monkeypatch):
    import itertools
    monkeypatch.setattr(server, "EXA_API_KEY", "exa-key")
    monkeypatch.setattr(server, "TAVILY_API_KEY", "tavily-key")
    monkeypatch.setattr(server, "_property_provider_counter", itertools.count())
    monkeypatch.setattr(server, "property_cache", server.TTLCache(600))
    calls = []
    async def empty(*args):
        calls.append("paid")
        return []
    async def searx(*args):
        calls.append("searxng")
        return [_property_fixture()], []
    monkeypatch.setattr(server, "_retrieve_property_exa", empty)
    monkeypatch.setattr(server, "_retrieve_property_tavily", empty)
    monkeypatch.setattr(server, "_retrieve_property_raw", searx)
    result = json.loads(asyncio.run(server._handle_property_search({"location": "Sampleton, TX", "target_price": 500000, "max_results": 1}))[0].text)
    assert calls == ["paid", "paid", "searxng"]
    assert result["meta"]["provider_used"] == "searxng"
    assert result["results"]


def test_property_bad_square_footage_does_not_abort_search():
    raw = {
        "title": "123 Main St, Sampleton, TX 00001 | $500,000",
        "url": "https://www.zillow.com/homedetails/123-Main-St/123_zpid/",
        "snippet": "For sale. , sqft; 3 beds, 2 baths",
    }
    candidate = server._parse_property_candidate(raw, 500000)
    assert candidate is not None
    assert candidate["sqft"] is None
    assert server._has_usable_property_candidates(
        [raw], 500000, "Sampleton, TX", True, True, None, None, "any")
    assert server._extract_numeric_feature(", sqft", r"\b([\d,]+)\s*sqft\b") is None


def test_discovery_metadata():
    tools = asyncio.run(server.list_tools())
    assert len({t.name for t in tools}) == 10
    for tool in tools:
        hints = tool.annotations
        assert hints.openWorldHint == (tool.name != "get_current_datetime") and hints.destructiveHint is False
        assert hints.readOnlyHint == (tool.name not in {'web_fetch_js', 'web_extract', 'web_research', 'extract_authorized_article'})


def test_health_and_http_auth(monkeypatch):
    async def check():
        transport = server.httpx.ASGITransport(app=server.McpApp())
        async with server.httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            monkeypatch.setattr(server, 'MCP_API_KEY', '')
            assert (await client.post('/mcp')).status_code == 503
            monkeypatch.setattr(server, 'MCP_API_KEY', 'fixture')
            assert (await client.post('/mcp')).status_code == 401
            assert set((await client.get('/health')).json()) == {'status', 'service', 'time'}
    asyncio.run(check())


def test_pinned_connection_and_redirect(monkeypatch):
    client = server.httpx.AsyncClient
    def respond(req):
        assert req.url.host == '1.1.1.1'
        assert req.headers['host'] == req.extensions['sni_hostname'] == 'example.org'
        return server.httpx.Response(302, headers={'location': 'https://example.org:22/'})
    async def resolve(*args, **kwargs):
        return [(None, None, None, None, ('1.1.1.1', 443))]
    async def check():
        monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', resolve)
        monkeypatch.setattr(server.httpx, 'AsyncClient', lambda **kw: client(transport=server.httpx.MockTransport(respond), **kw))
        with pytest.raises(ValueError, match='Port 22'):
            await server._safe_get('https://example.org/')
    asyncio.run(check())
