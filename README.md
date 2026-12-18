# MCP Web Search Pro V2

[![M8ven Score](https://m8ven.ai/badge/mcp/angeln-halo-mcp-web-search-pro-1el0du?v=f453bfeab1a5f0809748a2bfba8f24a2)](https://m8ven.ai/mcp/angeln-halo-mcp-web-search-pro-1el0du?s=readme)

Search the public web, extract articles and PDFs, and research a question across sources from an MCP client. General search runs through a private SearXNG container. No paid search account is required.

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

## Manage provider keys without editing configuration files

Open `http://127.0.0.1:8083/admin` in a browser on the Docker host or through an SSH tunnel. Use **ADMIN_TOKEN**, not the MCP client token. The initializer generates both credentials separately. Read only the relevant field locally with `grep '^ADMIN_TOKEN=' .env`. Never paste a token into a prompt. For an existing V2 installation without admin settings, back up `.env`, run `python3 init_config.py --upgrade` once, then `docker compose up -d --build`. Without both admin and vault settings, the admin page is unavailable and existing environment keys still work.

- **Save key** replaces the encrypted override immediately. **Clear saved key** restores the environment fallback. Existing keys are never sent back to the browser. **Test** checks an entered or active key against the provider with one small search, which may cost credits; it does not save the key.
- The default and the per-provider daily request ceiling apply to property searches. Tests and failed attempts count. The ceiling is shared across clients, including their own keys. It is not a dollar or credit budget. Explicit tool provider selections override the default. With no usable paid result, property search falls back to SearXNG.
- Clients may optionally send `X-Exa-API-Key` and `X-Tavily-API-Key` alongside MCP authorization. Each provider independently uses the **request header → saved key → environment** order. A missing header can still use a server-paid key. Disable client keys in the UI to reject overrides. Client values are request-scoped, not stored; cache partitions use process-local keyed hashes. These headers do not change `web_search`.
- Saved keys are encrypted with Fernet in the `settings` volume. Back up that volume and the separate `VAULT_KEY` in `.env` securely. Losing the vault key makes saved credentials unreadable. Keep the admin token and vault key out of MCP clients. Protect all remote traffic with TLS or a tunnel and redact headers and request bodies in any proxy logs. Anyone holding the MCP token can use shared paid providers.

## Configuration and data flow

Edit the generated `.env`, then run `docker compose up -d`. See `.env.example` for blank fields.

- `MCP_PORT` changes only the host port. SearXNG has no published port. A client in another container cannot use the host's loopback address; use a trusted Docker network and the service name `search` instead.
- `PROPERTY_SEARCH_PROVIDER=auto` uses SearXNG without paid credentials. With `EXA_API_KEY` or `TAVILY_API_KEY`, property queries may go to those providers and incur charges. With both keys, uncached requests alternate the first provider and can fall back to the other and then SearXNG. These keys do not change general `web_search`.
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
