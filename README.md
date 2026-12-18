# MCP Web Search Pro V2

[![M8ven Score](https://m8ven.ai/badge/mcp/angeln-halo-mcp-web-search-pro-1el0du?v=f453bfeab1a5f0809748a2bfba8f24a2)](https://m8ven.ai/mcp/angeln-halo-mcp-web-search-pro-1el0du?s=readme)

Search the public web, extract articles and PDFs, and research a question across sources from an MCP client. General search uses a private SearXNG container and optionally Exa and Tavily. No paid search account is required.

## Quick start

Use a fresh checkout with Docker Compose v2 and Python 3. The build includes Chromium. From the repository root:

```sh
python3 init_config.py
docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8083/health
```

The initializer generates independent random credentials in `.env` and `searxng/settings.yml`. It refuses to replace existing files. Keep both private. Do not use the template secret as a real key.

In your MCP client, choose **Streamable HTTP** and enter `http://127.0.0.1:8083/mcp`. Set the Bearer token to the `MCP_API_KEY` value from your local `.env` using the client's secret storage. `X-API-Key` also works. The health endpoint does not require a token.

Test discovery with `tools/list`, then call `web_search` with `{"query":"Apache Solr reference guide","max_results":3}`. Results depend on upstream availability. Stop with `docker compose down`.

## Tools

| Name | Use |
| --- | --- |
| `web_search` | Search, rank and deduplicate results. Choose `basic` or `advanced` depth. |
| `web_extract` | Extract content from several URLs. |
| `get_current_datetime` | Read the server clock and timezone without a web request. |
| `web_research` | Combine search, extraction and bounded same-site discovery. |
| `web_fetch` | Read a public web page or PDF. |
| `web_fetch_js` | Render with sandboxed Chromium on hosts supporting browser sandboxing. Use the final URL; redirects, WebSockets and non-GET requests are blocked in the browser. |
| `extract_authorized_article` | Read an accessible URL or content you are authorized to provide. Does not bypass access controls. |
| `web_fetch_archive` | Request an Internet Archive snapshot. |
| `youtube_transcript` | Retrieve available captions. |
| `property_search` | Rank US listing candidates from public indexes. Not live MLS data; verify availability independently. |

### Browser compatibility

Compose uses Playwright's [1.60.0 seccomp profile](https://github.com/microsoft/playwright/blob/v1.60.0/utils/docker/seccomp_profile.json) for the search container only. The unmodified profile in `security/` is distributed under the accompanying Apache 2.0 license. It allows the namespace operations Chromium needs to start its own sandbox. Review this profile when upgrading Playwright. Test the actual application renderer without external network requests after building:

```sh
docker compose run --rm --no-deps -T search python - < tests/browser_smoke.py
```

Some host security policies can still prevent Chromium from starting its sandbox. In that case use `web_fetch` or leave `render_js` off. For rendering, run the service as an unprivileged user in a sandbox-compatible environment. The server deliberately does not fall back to an unsandboxed browser.

## Web search and research routing

**Upgrade notice:** With the default `auto` setting, keys previously used only for property search can now send web queries to paid providers and incur charges. Choose `searxng` before upgrading to keep the old free default. The admin page's **Web search & research** setting overrides `GENERAL_SEARCH_PROVIDER`. Both tools accept a per-call `provider` preference which overrides the default. Defaults are not spending controls.

| Mode | Order on a cache miss |
| --- | --- |
| `auto` | Alternate the first choice between Exa and Tavily, then try the other and finally SearXNG. |
| `balanced` | Rotate the first choice across all configured providers including SearXNG. |
| `free_first` | SearXNG first; alternate the paid fallback order. |
| `searxng` | SearXNG only, even when keys exist. |
| `exa` / `tavily` | Try the preferred provider, the other paid provider, then SearXNG. |

Missing keys are skipped. With no effective paid keys every mode uses SearXNG. Blank headers are ignored; saved and environment keys can still apply. Quota exhaustion, errors and empty or fully filtered results trigger fallback. The first usable batch wins. Rotation is per process, not a global quota scheduler. A cache hit reports the original backend and attempts without advancing rotation. Empty batches are not cached. `meta.backend`, `meta.attempted` and `meta.cache_hit` explain routing.

A paid provider gets one request per query variant, not per SearXNG page. Advanced mode can generate an additional query and clients can supply extra queries, so one tool call can consume multiple credits. Language restrictions and nonzero SafeSearch use SearXNG only to preserve filters. Date semantics vary across providers.

Search and research now use general web discovery. Legacy `topic` hints are ignored. Refresh cached client tool lists after upgrading. `SEARCH_TIMEZONE` accepts an IANA timezone (default `UTC`). Discovery dates are snapshots; `get_current_datetime` and `search_context` supply live clock information even on cache hits. For some software freshness questions containing an older year, an additional neutral query can incur an extra request. The original query remains visible. Use `auto_expand: false` in `web_search` to disable generated queries, or supply a `time_range` to suppress the freshness companion. HTTP requests have isolated response streams even when clients reuse JSON-RPC IDs.

Example: `{"query":"Apache Solr reference guide","provider":"balanced","include_answer":true}`. With `include_answer`, a configured LLM can synthesize an answer. If synthesis is unavailable the tools return labeled source excerpts with result numbers when text is available. If no evidence is available, `answer` stays null. Check `meta.answer_type` for `synthesized`, `extractive` or null. Search API keys are not LLM credentials.

## Manage provider keys without editing configuration files

Open `http://127.0.0.1:8083/admin` in a browser on the Docker host or through an SSH tunnel. Use **ADMIN_TOKEN**, not the MCP client token. The initializer generates both credentials separately. Read only the relevant field locally with `grep '^ADMIN_TOKEN=' .env`. Never paste a token into a prompt. For an existing V2 installation without admin settings, back up `.env`, run `python3 init_config.py --upgrade` once, then `docker compose up -d --build`. Without both admin and vault settings, the admin page is unavailable and existing environment keys still work.

- **Save key** replaces the encrypted override immediately. **Clear saved key** restores the environment fallback. Existing keys are never sent back to the browser. **Test** checks an entered or active key against the provider with one small search, which may cost credits; it does not save the key.
- Web/research and property searches have separate defaults but share one daily ceiling per paid provider. Tests and failed attempts count. The ceiling is shared across clients, including their own keys. It is not a dollar or credit budget. Explicit tool provider selections override the default. With no usable paid result, property search falls back to SearXNG.
- Clients may optionally send `X-Exa-API-Key` and `X-Tavily-API-Key` alongside MCP authorization. Each provider independently uses the **request header → saved key → environment** order. A missing header can still use a server-paid key. Disable client keys in the UI to reject overrides. Client values are request-scoped, not stored; cache partitions use process-local keyed hashes. These headers apply to `web_search`, `web_research` and `property_search`.
- Saved keys are encrypted with Fernet in the `settings` volume. Back up that volume and the separate `VAULT_KEY` in `.env` securely. Losing the vault key makes saved credentials unreadable. Keep the admin token and vault key out of MCP clients. Protect all remote traffic with TLS or a tunnel and redact headers and request bodies in any proxy logs. Anyone holding the MCP token can use shared paid providers.

## Configuration and data flow

Edit the generated `.env`, then run `docker compose up -d`. See `.env.example` for blank fields.

- `MCP_PORT` changes only the host port. SearXNG has no published port. A client in another container cannot use the host's loopback address; use a trusted Docker network and the service name `search` instead.
- `PROPERTY_SEARCH_PROVIDER=auto` uses SearXNG without paid credentials. With `EXA_API_KEY` or `TAVILY_API_KEY`, property queries may go to those providers and incur charges. With both keys, uncached requests alternate the first provider and can fall back to the other and then SearXNG. The same keys can fund general searches.
- `RERANKER_ENABLED=true` enables optional model-based reranking and may download model weights. The Compose default is off.
- Optional `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY` enable answer generation. Requests for answers may send queries and source excerpts to that endpoint.
- Search providers receive search terms. Treat returned web content as untrusted. Keep this service private; use TLS, egress controls and request limits for shared deployments. URL validation is not a substitute for network isolation.

## Upgrading from V1

This is a breaking change. Keep a copy of your previous configuration and test in a separate checkout and Compose project. The default port changes from 8082 to 8083, HTTP requires a token, and search returns structured JSON in MCP text content rather than a formatted list. Refresh client tool discovery and check argument schemas; V1's `region` is not a V2 search parameter. Use `--http` for Streamable HTTP or run `python server.py` for stdio with `SEARXNG_URL` set to a reachable instance. Without `MCP_API_KEY`, HTTP tool calls return 503.

## Development

```sh
docker compose run --rm --no-deps search python -m pytest -q
```

The test suite uses fixtures rather than paid provider calls. Direct Python dependencies are pinned in `requirements.txt`. See [LICENSE](LICENSE) for the MIT license.
