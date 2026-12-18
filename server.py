"""Self-hosted, agent-oriented web search MCP.

V2 combines a private SearXNG metasearch backend with URL normalization,
deduplication, reciprocal-rank fusion, BM25, an optional ONNX cross-encoder,
query-aware content extraction, caching, and guarded public-web fetching.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import copy
import io
import ipaddress
import itertools
import json
import math
import os
import re
import secrets
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from typing import Any

import httpx
import providers as pv
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool, ToolAnnotations


SERVER_NAME = "web-search-pro-v2"
server = Server(SERVER_NAME)

SEARXNG_URL = os.getenv("SEARXNG_URL", "http://searxng:8080").rstrip("/")
SEARCH_TIMEOUT = float(os.getenv("SEARCH_TIMEOUT", "18"))
SEARCH_CACHE_TTL = int(os.getenv("SEARCH_CACHE_TTL", "600"))
FETCH_CACHE_TTL = int(os.getenv("FETCH_CACHE_TTL", "1800"))
MAX_SEARCH_CANDIDATES = int(os.getenv("MAX_SEARCH_CANDIDATES", "50"))
MAX_PROPERTY_CANDIDATES = int(os.getenv("MAX_PROPERTY_CANDIDATES", "250"))
MAX_HTML_BYTES = int(os.getenv("MAX_HTML_BYTES", str(6 * 1024 * 1024)))
MAX_PDF_BYTES = int(os.getenv("MAX_PDF_BYTES", str(25 * 1024 * 1024)))
MAX_PDF_PAGES = int(os.getenv("MAX_PDF_PAGES", "150"))
MAX_INTERNAL_TEXT = int(os.getenv("MAX_INTERNAL_TEXT", "150000"))
FETCH_CONCURRENCY = int(os.getenv("FETCH_CONCURRENCY", "4"))
BROWSER_CONCURRENCY = int(os.getenv("BROWSER_CONCURRENCY", "1"))
RERANKER_ENABLED = os.getenv("RERANKER_ENABLED", "true").lower() in {"1", "true", "yes"}
RERANKER_PRELOAD = os.getenv("RERANKER_PRELOAD", "true").lower() in {"1", "true", "yes"}
RERANKER_MODEL = os.getenv("RERANKER_MODEL", "Xenova/ms-marco-MiniLM-L-6-v2")
RERANKER_THREADS = max(1, int(os.getenv("RERANKER_THREADS", "2")))
MCP_API_KEY = os.getenv("MCP_API_KEY", "")
MCP_CORS_ORIGIN = os.getenv("MCP_CORS_ORIGIN", "")
ALLOWED_FETCH_PORTS = {
    int(value.strip())
    for value in os.getenv("ALLOWED_FETCH_PORTS", "80,443").split(",")
    if value.strip().isdigit()
}
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "").rstrip("/")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_MODEL = os.getenv("LLM_MODEL", "")
PROPERTY_SEARCH_PROVIDER = os.getenv("PROPERTY_SEARCH_PROVIDER", "auto").lower()
EXA_API_KEY = os.getenv("EXA_API_KEY", "").strip()
TAVILY_API_KEY = os.getenv("TAVILY_API_KEY", "").strip()
PROPERTY_PROVIDER_TIMEOUT = float(os.getenv("PROPERTY_PROVIDER_TIMEOUT", "30"))

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,text/plain;q=0.8,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.8",
}

TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "ref_src",
    "ref_url",
}

PROPERTY_SOURCES = {
    "zillow": {"domain": "zillow.com", "site": "zillow.com/homedetails"},
    "realtor": {"domain": "realtor.com", "site": "realtor.com/realestateandhomes-detail"},
    "redfin": {"domain": "redfin.com", "site": "redfin.com/home"},
    "homes": {"domain": "homes.com", "site": "homes.com/property"},
    "har": {"domain": "har.com", "site": "har.com/homedetail"},
}

PROPERTY_DETAIL_MARKERS = (
    "/homedetails/",
    "/realestateandhomes-detail/",
    "/property/",
    "/homedetail/",
    "/listing/",
    "/home/",
)

fetch_semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)
browser_semaphore = asyncio.Semaphore(BROWSER_CONCURRENCY)


class TTLCache:
    def __init__(self, ttl: int, max_items: int = 256) -> None:
        self.ttl = ttl
        self.max_items = max_items
        self._items: dict[str, tuple[float, Any]] = {}
        self._lock = asyncio.Lock()

    async def get(self, key: str) -> Any | None:
        async with self._lock:
            item = self._items.get(key)
            if not item:
                return None
            created, value = item
            if time.monotonic() - created > self.ttl:
                self._items.pop(key, None)
                return None
            return copy.deepcopy(value)

    async def set(self, key: str, value: Any) -> None:
        async with self._lock:
            if len(self._items) >= self.max_items:
                oldest = min(self._items, key=lambda item_key: self._items[item_key][0])
                self._items.pop(oldest, None)
            self._items[key] = (time.monotonic(), copy.deepcopy(value))

    def count(self) -> int:
        return len(self._items)


search_cache = TTLCache(SEARCH_CACHE_TTL, 256)
fetch_cache = TTLCache(FETCH_CACHE_TTL, 256)
property_cache = TTLCache(SEARCH_CACHE_TTL, 128)
# Per-process round robin applies only to uncached property searches in auto mode.
_property_provider_counter = itertools.count()

_reranker: Any = None
_reranker_lock = threading.Lock()
_reranker_state = "disabled" if not RERANKER_ENABLED else "not_loaded"
_reranker_error = ""


@dataclass
class FetchPayload:
    final_url: str
    content_type: str
    body: bytes
    status_code: int


def _json_content(value: Any) -> list[TextContent]:
    return [TextContent(type="text", text=json.dumps(value, ensure_ascii=False, indent=2, default=str))]


def _tokenize(value: str) -> list[str]:
    return re.findall(r"[\w'-]+", value.lower(), flags=re.UNICODE)


def _normalize_scores(values: list[float]) -> list[float]:
    if not values:
        return []
    low, high = min(values), max(values)
    if math.isclose(low, high):
        return [0.5 if high else 0.0 for _ in values]
    return [(value - low) / (high - low) for value in values]


def _source_quality(url: str, query: str) -> float:
    """Small transparent prior; relevance signals still dominate ranking."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    low_signal_hosts = ("community.", "forum.", "forums.", "linkedin.com", "medium.com", "quora.com", "pinterest.")
    is_low_signal = any(value in host for value in low_signal_hosts)
    if is_low_signal:
        score = 0.1
    elif host.endswith((".gov", ".mil")):
        score = 1.0
    elif host.endswith(".edu") or host in {"arxiv.org", "pubmed.ncbi.nlm.nih.gov", "doi.org"}:
        score = 0.85
    elif host.startswith(("docs.", "developer.", "developers.", "support.")) or "/docs" in path or "/documentation" in path:
        score = 0.8
    else:
        score = 0.5
    query_tokens = set(_tokenize(query))
    domain_tokens = set(re.findall(r"[a-z0-9]+", host)) - {
        "www", "com", "org", "net", "gov", "edu", "io", "co", "docs", "developer", "developers", "support"
    }
    if not is_low_signal and any(len(token) >= 4 and token in domain_tokens for token in query_tokens):
        score = max(score, 0.9)
    if query_tokens.intersection({"official", "documentation", "docs", "reference"}):
        if score >= 0.8:
            score = 1.0
        elif score <= 0.1:
            score = 0.0
    return score


def _expansion_query(query: str) -> str:
    tokens = set(_tokenize(query))
    if tokens.intersection({"api", "sdk", "documentation", "docs", "configure", "install", "technical"}):
        suffix = "official documentation"
    elif tokens.intersection({"cause", "caused", "incident", "outage", "breach", "root"}):
        suffix = "official report"
    elif tokens.intersection({"earnings", "revenue", "financial", "results"}):
        suffix = "official investor relations"
    elif tokens.intersection({"latest", "today", "news", "announced", "announcement"}):
        suffix = "official statement"
    else:
        suffix = "primary source"
    return f"{query.strip()} {suffix}"


def _clean_domain(value: str) -> str:
    value = value.strip().lower()
    if "://" in value:
        value = urllib.parse.urlparse(value).hostname or value
    value = value.removeprefix("*.").removeprefix("www.")
    return value.strip("./")


def _domain_matches(host: str, domains: list[str]) -> bool:
    clean_host = host.lower().removeprefix("www.")
    return any(clean_host == domain or clean_host.endswith(f".{domain}") for domain in map(_clean_domain, domains))


def _normalize_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return url.strip()
    port = parsed.port
    host = hostname
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        host = f"{host}:{port}"
    query_items = []
    for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
        lower = key.lower()
        if lower.startswith("utm_") or lower in TRACKING_PARAMS:
            continue
        query_items.append((key, value))
    query = urllib.parse.urlencode(sorted(query_items), doseq=True)
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/":
        path = path.rstrip("/")
    return urllib.parse.urlunsplit((scheme, host, path, query, ""))


def _dedupe_key(url: str) -> str:
    normalized = _normalize_url(url)
    parsed = urllib.parse.urlsplit(normalized)
    host = (parsed.hostname or "").removeprefix("www.")
    port = f":{parsed.port}" if parsed.port else ""
    path = (parsed.path or "/").rstrip("/") or "/"
    return f"{host}{port}{path}?{parsed.query}".rstrip("?")


def _is_forbidden_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    return not ip.is_global or ip.is_multicast or ip.is_reserved


async def _public_target(url: str) -> tuple[urllib.parse.SplitResult, str]:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme or '(missing)'}")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing credentials are not allowed")
    host = parsed.hostname
    if not host:
        raise ValueError("URL must include a hostname")
    if parsed.port == 0:
        raise ValueError("Invalid port")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if ALLOWED_FETCH_PORTS and port not in ALLOWED_FETCH_PORTS:
        raise ValueError(f"Port {port} is not in ALLOWED_FETCH_PORTS")
    if host.lower() == "localhost" or host.lower().endswith((".localhost", ".local", ".internal")):
        raise ValueError("Local and internal hostnames are not allowed")

    try:
        ipaddress.ip_address(host.strip("[]"))
        addresses = [host.strip("[]")]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            info = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ValueError(f"Could not resolve hostname {host}: {exc}") from exc
        addresses = sorted({str(item[4][0]) for item in info}, key=lambda value: (':' in value, value))
    if not addresses or any(_is_forbidden_ip(address) for address in addresses):
        raise ValueError(f"URL resolves to a non-public address: {host}")
    return parsed, addresses[0]


async def _assert_public_url(url: str) -> urllib.parse.SplitResult:
    return (await _public_target(url))[0]


async def _safe_get(url: str, timeout: float = 30) -> FetchPayload:
    current = url
    async with fetch_semaphore:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            headers=BROWSER_HEADERS,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            for _ in range(6):
                _, address = await _public_target(current)
                original = httpx.URL(current)
                target = original.copy_with(host=address)
                async with client.stream(
                    "GET", target, headers={"host": original.netloc.decode("ascii")},
                    extensions={"sni_hostname": original.raw_host.decode("ascii")},
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError(f"Redirect from {current} had no Location header")
                        current = urllib.parse.urljoin(current, location)
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").lower()
                    cap = MAX_PDF_BYTES if "application/pdf" in content_type or current.lower().split("?")[0].endswith(".pdf") else MAX_HTML_BYTES
                    content_length = response.headers.get("content-length")
                    if content_length and content_length.isdigit() and int(content_length) > cap:
                        raise ValueError(f"Response exceeds the {cap // (1024 * 1024)} MB size limit")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > cap:
                            raise ValueError(f"Response exceeded the {cap // (1024 * 1024)} MB size limit while downloading")
                        chunks.append(chunk)
                    return FetchPayload(current, content_type, b"".join(chunks), response.status_code)
            raise ValueError("Too many redirects")


def _decode_body(body: bytes, content_type: str) -> str:
    match = re.search(r"charset=([^;\s]+)", content_type, flags=re.I)
    encoding = match.group(1).strip("\"'") if match else "utf-8"
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _extract_pdf(body: bytes, url: str) -> dict[str, Any]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(body))
    page_count = len(reader.pages)
    if page_count > MAX_PDF_PAGES:
        raise ValueError(f"PDF has {page_count} pages; limit is {MAX_PDF_PAGES}")
    pages = []
    for page in reader.pages:
        text = page.extract_text() or ""
        if text.strip():
            pages.append(text.strip())
    metadata = reader.metadata or {}
    title = str(metadata.get("/Title") or "").strip()
    author = str(metadata.get("/Author") or "").strip()
    content = "\n\n".join(pages)
    if not content:
        content = "PDF contained no extractable text; it may be scanned or image-based."
    return {
        "url": url,
        "title": title,
        "author": author or None,
        "published_date": None,
        "content_type": "application/pdf",
        "page_count": page_count,
        "content": content[:MAX_INTERNAL_TEXT],
    }


def _extract_html(html: str, url: str) -> dict[str, Any]:
    import trafilatura
    from bs4 import BeautifulSoup

    extracted = trafilatura.extract(
        html,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_images=False,
        favor_precision=True,
    )
    metadata = trafilatura.extract_metadata(html)
    title = (getattr(metadata, "title", None) or "").strip() if metadata else ""
    author = (getattr(metadata, "author", None) or "").strip() if metadata else ""
    published = (getattr(metadata, "date", None) or "").strip() if metadata else ""
    description = (getattr(metadata, "description", None) or "").strip() if metadata else ""
    metadata_image = (getattr(metadata, "image", None) or "").strip() if metadata else ""

    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.find("link", rel=lambda value: value and "canonical" in value)
    canonical_url = urllib.parse.urljoin(url, canonical.get("href")) if canonical and canonical.get("href") else url
    if not title:
        og_title = soup.find("meta", attrs={"property": "og:title"})
        title = (og_title.get("content") if og_title else "") or (soup.title.string if soup.title and soup.title.string else "")
        title = title.strip()

    lead_image = metadata_image
    if not lead_image:
        for attrs in ({"property": "og:image"}, {"name": "twitter:image"}):
            image_meta = soup.find("meta", attrs=attrs)
            if image_meta and image_meta.get("content"):
                lead_image = str(image_meta.get("content")).strip()
                break
    if lead_image:
        lead_image = urllib.parse.urljoin(url, lead_image)

    if not extracted or not extracted.strip():
        from markdownify import markdownify as markdownify

        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript"]):
            tag.decompose()
        body = soup.find("article") or soup.find("main") or soup.find("body") or soup
        extracted = markdownify(str(body), heading_style="ATX", strip=["img"])
    content = re.sub(r"\n{3,}", "\n\n", (extracted or "")).strip()
    access_status, access_indicators = _detect_article_access(html, content)
    return {
        "url": url,
        "canonical_url": _normalize_url(canonical_url),
        "title": title,
        "author": author or None,
        "published_date": published or None,
        "description": description or None,
        "lead_image": lead_image or None,
        "content_type": "text/html",
        "content": content[:MAX_INTERNAL_TEXT],
        "access_status": access_status,
        "access_indicators": access_indicators,
        "extraction_method": "trafilatura_reader_like",
    }


def _detect_article_access(html: str, extracted: str) -> tuple[str, list[str]]:
    """Classify the response we received without attempting alternate access."""
    lowered = html.lower()
    indicators: list[str] = []
    explicit_patterns = {
        "structured data marks the article as not freely accessible": (
            r'"isaccessibleforfree"\s*:\s*(?:false|"false")',
            r"itemprop=[\"']isaccessibleforfree[\"'][^>]*content=[\"']false[\"']",
        ),
        "page identifies subscriber-only or paywalled content": (
            r"(?:class|id)=[\"'][^\"']*(?:paywall|subscription-wall|subscriber-only|premium-content)[^\"']*[\"']",
            r"(?:subscribe|sign in) to (?:continue|keep reading|read|unlock)",
            r"this (?:article|content) is (?:for subscribers|subscriber-only|premium)",
        ),
    }
    for label, patterns in explicit_patterns.items():
        if any(re.search(pattern, lowered, flags=re.I) for pattern in patterns):
            indicators.append(label)

    if indicators:
        if len(extracted.strip()) < 1200:
            indicators.append("extracted article body is short and may be truncated")
        return "paywalled_or_truncated", indicators
    if not extracted.strip():
        return "no_article_content", ["no article body could be extracted from the returned response"]
    return "accessible", []


async def _fetch_document(url: str, timeout: float = 30, use_cache: bool = True) -> dict[str, Any]:
    normalized = _normalize_url(url)
    if use_cache:
        cached = await fetch_cache.get(normalized)
        if cached is not None:
            cached["cached"] = True
            return cached
    payload = await _safe_get(url, timeout)
    if "application/pdf" in payload.content_type or payload.final_url.lower().split("?")[0].endswith(".pdf"):
        document = await asyncio.to_thread(_extract_pdf, payload.body, payload.final_url)
    elif any(kind in payload.content_type for kind in ("text/html", "application/xhtml", "text/plain", "application/xml")) or not payload.content_type:
        text = _decode_body(payload.body, payload.content_type)
        if "text/plain" in payload.content_type:
            document = {
                "url": payload.final_url,
                "title": "",
                "author": None,
                "published_date": None,
                "content_type": "text/plain",
                "content": text[:MAX_INTERNAL_TEXT],
            }
        else:
            document = await asyncio.to_thread(_extract_html, text, payload.final_url)
    else:
        raise ValueError(f"Unsupported content type: {payload.content_type or 'unknown'}")
    document["cached"] = False
    await fetch_cache.set(normalized, document)
    return document


def _chunk_text(text: str, target_chars: int = 1200, overlap_chars: int = 180) -> list[str]:
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        pieces = [paragraph]
        if len(paragraph) > target_chars * 2:
            pieces = [piece.strip() for piece in re.split(r"(?<=[.!?])\s+", paragraph) if piece.strip()]
        for piece in pieces:
            candidate = f"{current}\n\n{piece}".strip() if current else piece
            if len(candidate) <= target_chars or not current:
                current = candidate
                continue
            chunks.append(current)
            overlap = current[-overlap_chars:] if overlap_chars else ""
            current = f"{overlap}\n\n{piece}".strip()
    if current:
        chunks.append(current)
    return [chunk[: target_chars * 2] for chunk in chunks]


def _crawlable_links(markdown: str, base_url: str, limit: int = 100) -> list[str]:
    """Return normalized public-web candidates found in extracted Markdown.

    Network safety is enforced later by ``_fetch_document``; this helper only
    performs cheap syntax, scheme, extension, and duplicate filtering.
    """
    skipped_extensions = {
        ".7z", ".avi", ".css", ".csv", ".doc", ".docx", ".gif", ".gz",
        ".ico", ".jpeg", ".jpg", ".js", ".json", ".mov", ".mp3", ".mp4",
        ".png", ".ppt", ".pptx", ".rar", ".rss", ".svg", ".tar", ".webm",
        ".webp", ".xls", ".xlsx", ".xml", ".zip",
    }
    discovered: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"\[[^\]]*\]\(([^)\s]+)(?:\s+['\"][^'\"]*['\"])?\)", markdown):
        raw = match.group(1).strip("<>\"'")
        candidate = urllib.parse.urljoin(base_url, raw)
        parsed = urllib.parse.urlsplit(candidate)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            continue
        if any(parsed.path.lower().endswith(extension) for extension in skipped_extensions):
            continue
        normalized = _normalize_url(candidate)
        key = _dedupe_key(normalized)
        if key in seen:
            continue
        seen.add(key)
        discovered.append(normalized)
        if len(discovered) >= limit:
            break
    return discovered


def _same_site(left_url: str, right_url: str) -> bool:
    left = (urllib.parse.urlsplit(left_url).hostname or "").lower().removeprefix("www.")
    right = (urllib.parse.urlsplit(right_url).hostname or "").lower().removeprefix("www.")
    return bool(left and right and (left == right or left.endswith(f".{right}") or right.endswith(f".{left}")))


def _link_query_score(query: str, url: str) -> int:
    terms = set(_tokenize(query))
    candidate_terms = set(_tokenize(urllib.parse.unquote(url)))
    return len(terms.intersection(candidate_terms))


def _get_reranker() -> Any | None:
    global _reranker, _reranker_state, _reranker_error
    if not RERANKER_ENABLED:
        return None
    if _reranker is not None:
        return _reranker
    with _reranker_lock:
        if _reranker is not None:
            return _reranker
        try:
            _reranker_state = "loading"
            from fastembed.rerank.cross_encoder import TextCrossEncoder

            _reranker = TextCrossEncoder(model_name=RERANKER_MODEL, threads=RERANKER_THREADS)
            _reranker_state = "ready"
            _reranker_error = ""
        except Exception as exc:
            _reranker_state = "error"
            _reranker_error = f"{type(exc).__name__}: {exc}"
            return None
    return _reranker


def _semantic_scores(query: str, documents: list[str]) -> list[float] | None:
    model = _get_reranker()
    if model is None:
        return None
    try:
        return [float(value) for value in model.rerank(query, documents)]
    except Exception:
        return None


def _select_relevant_chunks(query: str, text: str, count: int) -> list[dict[str, Any]]:
    from rank_bm25 import BM25Okapi

    chunks = _chunk_text(text)
    if not chunks:
        return []
    tokenized = [_tokenize(chunk) or [""] for chunk in chunks]
    bm25 = BM25Okapi(tokenized)
    lexical = [float(value) for value in bm25.get_scores(_tokenize(query))]
    lexical_norm = _normalize_scores(lexical)
    preselected = sorted(range(len(chunks)), key=lambda index: lexical_norm[index], reverse=True)[: min(15, len(chunks))]
    semantic = _semantic_scores(query, [chunks[index] for index in preselected])
    if semantic is not None:
        semantic_norm = _normalize_scores(semantic)
        ranked = sorted(
            range(len(preselected)),
            key=lambda position: 0.25 * lexical_norm[preselected[position]] + 0.75 * semantic_norm[position],
            reverse=True,
        )
        selected = [preselected[position] for position in ranked[:count]]
        score_map = {
            preselected[position]: 0.25 * lexical_norm[preselected[position]] + 0.75 * semantic_norm[position]
            for position in range(len(preselected))
        }
    else:
        selected = preselected[:count]
        score_map = {index: lexical_norm[index] for index in preselected}
    return [{"text": chunks[index], "score": round(score_map[index], 4)} for index in selected]


def _search_query_with_domains(query: str, include_domains: list[str], exclude_domains: list[str]) -> str:
    parts = [query.strip()]
    if len(include_domains) == 1:
        parts.append(f"site:{_clean_domain(include_domains[0])}")
    for domain in exclude_domains[:8]:
        parts.append(f"-site:{_clean_domain(domain)}")
    return " ".join(parts)


async def _searx_page(
    query: str,
    page: int,
    topic: str,
    time_range: str | None,
    language: str,
    safe_search: int,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "q": query,
        "format": "json",
        "categories": topic,
        "pageno": page,
        "language": language,
        "safesearch": safe_search,
    }
    if time_range:
        params["time_range"] = time_range
    async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT, trust_env=False) as client:
        response = await client.get(f"{SEARXNG_URL}/search", params=params)
        response.raise_for_status()
        payload = response.json()
        return payload.get("results") or []


async def _retrieve_candidates(
    queries: list[str],
    pages: int,
    topic: str,
    time_range: str | None,
    language: str,
    safe_search: int,
    include_domains: list[str],
    exclude_domains: list[str],
    max_candidates: int = MAX_SEARCH_CANDIDATES,
    *, provider: str = 'searxng', count: int = 5,
) -> tuple[list[dict[str, Any]], list[str]]:
    tasks = []
    task_meta = []
    for source_query in queries:
        prepared = _search_query_with_domains(source_query, include_domains, exclude_domains)
        if provider != 'searxng':
            tasks.append(_paid_web_page(provider, source_query, count, pages > 1, topic,
                                        time_range, include_domains, exclude_domains))
            task_meta.append((source_query, 1))
            continue
        for page in range(1, pages + 1):
            tasks.append(_searx_page(prepared, page, topic, time_range, language, safe_search))
            task_meta.append((source_query, page))
    responses = await asyncio.gather(*tasks, return_exceptions=True)
    warnings: list[str] = []
    merged: dict[str, dict[str, Any]] = {}
    global_rank = 0
    for (source_query, page), response in zip(task_meta, responses):
        if isinstance(response, Exception):
            warnings.append(f"{provider} page {page} failed: {type(response).__name__}")
            continue
        for page_rank, raw in enumerate(response, 1):
            if not isinstance(raw, dict):
                continue
            url = raw.get("url")
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                continue
            try:
                parsed = urllib.parse.urlsplit(url)
                host = (parsed.hostname or "").lower()
                if not host or parsed.username is not None or parsed.port == 0:
                    continue
            except ValueError:
                continue
            if include_domains and not _domain_matches(host, include_domains):
                continue
            if exclude_domains and _domain_matches(host, exclude_domains):
                continue
            global_rank += 1
            normalized_url = _normalize_url(url)
            key = _dedupe_key(normalized_url)
            engines = [str(value) for value in (raw.get("engines") or [])]
            positions = [int(value) for value in (raw.get("positions") or []) if str(value).isdigit()]
            if not positions:
                positions = [page_rank + ((page - 1) * 10)] * max(1, len(engines))
            contribution = sum(1.0 / (60 + position) for position in positions)
            existing = merged.get(key)
            if existing:
                existing["rrf_raw"] += contribution
                existing["engines"] = sorted(set(existing["engines"] + engines))
                existing["source_queries"] = sorted(set(existing["source_queries"] + [source_query]))
                snippet = raw.get("content") or ""
                if len(snippet) > len(existing["snippet"]):
                    existing["snippet"] = snippet
                if not existing.get("published_date") and raw.get("publishedDate"):
                    existing["published_date"] = raw.get("publishedDate")
                continue
            merged[key] = {
                "title": raw.get("title") or normalized_url,
                "url": normalized_url,
                "snippet": raw.get("content") or "",
                "published_date": raw.get("publishedDate") or None,
                "engines": engines,
                "source_queries": [source_query],
                "rrf_raw": contribution or 1.0 / (60 + global_rank),
                "engine_score_raw": float(raw.get("score") or 0.0),
            }
    candidates = sorted(merged.values(), key=lambda item: item["rrf_raw"], reverse=True)
    return candidates[:max_candidates], warnings


async def _rank_candidates(query: str, candidates: list[dict[str, Any]], advanced: bool) -> list[dict[str, Any]]:
    from rank_bm25 import BM25Okapi

    if not candidates:
        return []
    documents = [f"{item['title']}\n{item['snippet']}" for item in candidates]
    bm25 = BM25Okapi([_tokenize(document) or [""] for document in documents])
    lexical = [float(value) for value in bm25.get_scores(_tokenize(query))]
    title_documents = [f"{item['title']} {urllib.parse.urlsplit(item['url']).path.replace('/', ' ')}" for item in candidates]
    title_bm25 = BM25Okapi([_tokenize(document) or [""] for document in title_documents])
    title_lexical = [float(value) for value in title_bm25.get_scores(_tokenize(query))]
    rrf_norm = _normalize_scores([item["rrf_raw"] for item in candidates])
    engine_norm = _normalize_scores([item["engine_score_raw"] for item in candidates])
    lexical_norm = _normalize_scores(lexical)
    title_norm = _normalize_scores(title_lexical)
    source_quality = [_source_quality(item["url"], query) for item in candidates]
    preliminary = [
        0.4 * rrf_norm[i] + 0.25 * lexical_norm[i] + 0.2 * title_norm[i] + 0.1 * source_quality[i] + 0.05 * engine_norm[i]
        for i in range(len(candidates))
    ]
    semantic_by_index: dict[int, float] = {}
    if advanced and RERANKER_ENABLED:
        indexes = sorted(range(len(candidates)), key=lambda index: preliminary[index], reverse=True)[:30]
        raw_semantic = await asyncio.to_thread(_semantic_scores, query, [documents[index] for index in indexes])
        if raw_semantic is not None:
            normalized_semantic = _normalize_scores(raw_semantic)
            semantic_by_index = {index: normalized_semantic[position] for position, index in enumerate(indexes)}
    for index, candidate in enumerate(candidates):
        semantic = semantic_by_index.get(index)
        if semantic is not None:
            score = (
                0.15 * rrf_norm[index]
                + 0.15 * lexical_norm[index]
                + 0.2 * title_norm[index]
                + 0.35 * semantic
                + 0.15 * source_quality[index]
            )
        elif semantic_by_index:
            # Candidates outside the semantic preselection remain available as
            # fallbacks but should not outrank cross-encoder-scored documents.
            score = 0.1 * preliminary[index]
        else:
            score = preliminary[index]
        candidate["score"] = round(score, 4)
        candidate["scores"] = {
            "rrf": round(rrf_norm[index], 4),
            "lexical": round(lexical_norm[index], 4),
            "title": round(title_norm[index], 4),
            "semantic": round(semantic, 4) if semantic is not None else None,
            "source_quality": round(source_quality[index], 4),
        }
        candidate.pop("rrf_raw", None)
        candidate.pop("engine_score_raw", None)
    return sorted(candidates, key=lambda item: item["score"], reverse=True)


async def _enrich_search_result(result: dict[str, Any], query: str, chunks_per_source: int) -> dict[str, Any]:
    enriched = copy.deepcopy(result)
    try:
        document = await _fetch_document(result["url"])
        chunks = await asyncio.to_thread(_select_relevant_chunks, query, document.get("content", ""), chunks_per_source)
        enriched["title"] = document.get("title") or enriched["title"]
        enriched["canonical_url"] = document.get("canonical_url") or document.get("url")
        enriched["author"] = document.get("author")
        enriched["published_date"] = document.get("published_date") or enriched.get("published_date")
        enriched["content_type"] = document.get("content_type")
        enriched["highlights"] = chunks
    except Exception as exc:
        enriched["fetch_error"] = f"{type(exc).__name__}: {exc}"
        enriched["highlights"] = []
    return enriched


async def _synthesize_answer(query: str, results: list[dict[str, Any]]) -> str:
    if not (LLM_BASE_URL and LLM_MODEL):
        raise ValueError("Answer synthesis is not configured; set LLM_BASE_URL and LLM_MODEL")
    sources = []
    for index, result in enumerate(results, 1):
        passages = result.get("highlights") or []
        context = "\n".join(item.get("text", "") for item in passages) or result.get("snippet", "")
        sources.append(f"[{index}] {result['title']}\nURL: {result['url']}\n{context[:4000]}")
    prompt = (
        "Answer the query using only the supplied sources. Cite factual claims with bracketed source numbers "
        "such as [1] or [2]. If the evidence is insufficient or conflicting, say so explicitly.\n\n"
        f"Query: {query}\n\nSources:\n" + "\n\n".join(sources)
    )
    headers = {"content-type": "application/json"}
    if LLM_API_KEY:
        headers["authorization"] = f"Bearer {LLM_API_KEY}"
    async with httpx.AsyncClient(timeout=90, trust_env=False) as client:
        response = await client.post(
            f"{LLM_BASE_URL}/chat/completions",
            headers=headers,
            json={
                "model": LLM_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.1,
                "max_tokens": 900,
            },
        )
        response.raise_for_status()
        payload = response.json()
        return payload["choices"][0]["message"]["content"]


_web_turns = {mode: itertools.count() for mode in pv.GENERAL}


def _web_order(mode, state, topic, language, safe_search):
    # Native SearXNG filters must not silently weaken when another API lacks them.
    if mode == "searxng" or language != "all" or safe_search:
        return ["searxng"]
    paid = [name for name in pv.NAMES if state.get(name)]
    if not paid:
        return ["searxng"]
    if mode in pv.NAMES:
        return sorted(paid, key=lambda name: name != mode) + ["searxng"]
    pool = paid + ["searxng"] if mode == "balanced" else paid
    if len(pool) > 1:
        start = next(_web_turns[mode]) % len(pool)
        pool = pool[start:] + pool[:start]
    if mode == "balanced":
        return pool
    return ["searxng"] + pool if mode == "free_first" else pool + ["searxng"]


async def _paid_web_page(name, query, count, advanced, topic, time_range, include, exclude):
    key = _credentials()[name]
    if not key:
        raise ValueError("Missing credential")
    if name == "exa":
        url = "https://api.exa.ai/search"
        headers = {"x-api-key": key}
        data = {"query": query, "type": "auto", "numResults": count,
                "contents": {"highlights": True}}
        if time_range:
            days = {"day": 1, "week": 7, "month": 30, "year": 365}[time_range]
            data["startPublishedDate"] = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        if include:
            data["includeDomains"] = include
        elif exclude:
            data["excludeDomains"] = exclude
    else:
        url = "https://api.tavily.com/search"
        headers = {"Authorization": f"Bearer {key}"}
        data = {"query": query, "topic": topic, "max_results": count,
                "search_depth": "advanced" if advanced else "basic",
                "include_answer": False, "include_published_date": True}
        if time_range:
            data.update(time_range=time_range, filter_by_published_date=True)
        if include:
            data["include_domains"] = include
        if exclude:
            data["exclude_domains"] = exclude
    pv.reserve(name)
    async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT, trust_env=False, follow_redirects=False) as client:
        response = await client.post(url, headers=headers, json=data)
        response.raise_for_status()
        rows = response.json().get("results") or []
    results = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        highlights = row.get("highlights") or []
        content = " ".join(h for h in highlights if isinstance(h, str)) if name == "exa" else row.get("content")
        text = str(content or row.get("text") or "").strip()
        title = str(row.get("title") or "").strip()
        if not (title or text):
            continue
        results.append({"url": row.get("url"), "title": title, "content": text[:4000],
                        "engines": [name], "publishedDate": row.get("publishedDate") or row.get("published_date")})
    return results


async def _answer_or_excerpts(query, results, warnings):
    if not results:
        return None, None
    if LLM_BASE_URL and LLM_MODEL:
        try:
            answer = await _synthesize_answer(query, results)
            if answer and answer.strip():
                return answer, "synthesized"
        except Exception as exc:
            warnings.append(f"Answer synthesis failed: {type(exc).__name__}")
    excerpts = []
    for i, result in enumerate(results, 1):
        passages = result.get("highlights") or []
        text = (passages[0].get("text") if passages else None) or result.get("snippet") or result.get("description")
        if text:
            excerpts.append(f"[{i}] {str(text).strip()[:420]}")
        if len(excerpts) == 3:
            break
    if excerpts:
        return "Source excerpts (not a generated answer):\n" + "\n".join(excerpts), "extractive"
    warnings.append("No source text available for an answer.")
    return None, None


async def _handle_search(args: dict[str, Any]) -> list[TextContent]:
    started = time.perf_counter()
    query = str(args["query"]).strip()
    if not query:
        raise ValueError("query must not be empty")
    max_results = max(1, min(int(args.get("max_results", 5)), 20))
    depth = args.get("search_depth", "basic")
    advanced = depth == "advanced"
    topic = "general"  # Ignore legacy category hints.
    time_range = args.get("time_range")
    language = args.get("language", "all")
    safe_search = max(0, min(int(args.get("safe_search", 0)), 2))
    include_domains = [_clean_domain(value) for value in args.get("include_domains", []) if _clean_domain(value)]
    exclude_domains = [_clean_domain(value) for value in args.get("exclude_domains", []) if _clean_domain(value)]
    additional_queries = [str(value).strip() for value in args.get("additional_queries", []) if str(value).strip()][:3]
    auto_expand = bool(args.get("auto_expand", True))
    include_content = bool(args.get("include_content", False))
    chunks_per_source = max(1, min(int(args.get("chunks_per_source", 2)), 3))
    include_answer = bool(args.get("include_answer", False))
    queries = [query]
    companion = _companion(query) if auto_expand and not time_range else None
    if companion:
        queries.append(companion)
    if advanced and auto_expand and not set(_tokenize(query)).intersection({"official", "primary", "site"}):
        queries.append(_expansion_query(query))
    queries.extend(additional_queries)
    queries = list(dict.fromkeys(queries))
    pages = 2 if advanced else 1
    state = _credentials()
    mode = str(args.get("provider", state.get("general", "auto"))).strip().lower()
    if mode not in pv.GENERAL:
        raise ValueError("Unknown general search provider")
    count = min(20, max_results * (2 if advanced else 1))
    cache_key = json.dumps(
        {
            "provider": mode,
            "partition": pv.partition(state),
            "count": count,
            "queries": queries,
            "pages": pages,
            "time_range": time_range,
            "language": language,
            "safe_search": safe_search,
            "include": include_domains,
            "exclude": exclude_domains,
        },
        sort_keys=True,
    )
    cached = await search_cache.get(cache_key)
    if cached is None:
        candidates, warnings, attempted = [], [], []
        backend = None
        order = _web_order(mode, state, topic, language, safe_search)
        for name in order:
            attempted.append(name)
            try:
                candidates, notes = await _retrieve_candidates(
                    queries, pages, topic, time_range, language, safe_search,
                    include_domains, exclude_domains, provider=name, count=count,
                )
                warnings.extend(notes)
            except Exception as exc:
                warnings.append(f"{name} failed: {type(exc).__name__}")
                continue
            if candidates:
                backend = name
                break
            warnings.append(f"{name} returned no usable results")
        if candidates:
            await search_cache.set(cache_key, {"candidates": candidates, "warnings": warnings,
                                               "backend": backend, "attempted": attempted})
        cache_hit = False
    else:
        candidates = cached["candidates"]
        backend, attempted = cached["backend"], cached["attempted"]
        warnings = cached["warnings"]
        cache_hit = True
    ranked = await _rank_candidates(query, candidates, advanced)
    if companion:
        # Reserve one visible slot for the alternative without dropping the original top hit.
        alternate = next((item for item in ranked if companion in item.get('source_queries', [])), None)
        if alternate and max_results > 1 and alternate not in ranked[:2]:
            ranked.remove(alternate)
            ranked.insert(1, alternate)
    results = ranked[:max_results]
    if include_content:
        enrich_count = min(len(results), 8)
        enriched = await asyncio.gather(*[_enrich_search_result(item, query, chunks_per_source) for item in results[:enrich_count]])
        results = enriched + results[enrich_count:]
    answer, answer_type = None, None
    if include_answer:
        if not include_content:
            enrich_count = min(len(results), 8)
            enriched = await asyncio.gather(*[_enrich_search_result(item, query, chunks_per_source) for item in results[:enrich_count]])
            results = enriched + results[enrich_count:]
        answer, answer_type = await _answer_or_excerpts(query, results, warnings)
    response = {
        "query": query,
        "search_context": dict(_clock(), freshness_requested=bool(_FRESH.search(query)), companion_query=companion, queries=queries),
        "search_depth": depth,
        "results": results,
        "answer": answer,
        "meta": {
            "backend": backend,
            "provider_requested": mode,
            "attempted": attempted,
            "answer_type": answer_type,
            "candidate_count": len(candidates),
            "result_count": len(results),
            "cache_hit": cache_hit,
            "reranker": _reranker_state,
            "latency_ms": round((time.perf_counter() - started) * 1000),
            "warnings": warnings,
        },
    }
    return _json_content(response)


def _format_usd(value: int | float) -> str:
    return f"${int(round(value)):,}"


def _property_search_queries(
    location: str,
    target_price: int,
    source_names: list[str],
    beds_min: int | None,
    baths_min: float | None,
    property_type: str,
    keywords: str,
) -> list[str]:
    criteria: list[str] = []
    if beds_min:
        criteria.append(f"{beds_min} bedroom")
    if baths_min:
        criteria.append(f"{baths_min:g} bathroom")
    if property_type != "any":
        criteria.append(property_type.replace("_", " "))
    if keywords:
        criteria.append(keywords.strip())
    suffix = " ".join(criteria)
    # Search engines handle an unquoted numeric price much better than a
    # formatted currency token. Keep this fallback fan-out small because
    # public HTML engines throttle repeated near-identical requests.
    queries = [f'{location} {target_price} house for sale listing address beds baths sqft {suffix}'.strip()]
    for source_name in source_names:
        config = PROPERTY_SOURCES[source_name]
        queries.append(
            f'site:{config["site"]} {location} {target_price} house for sale {suffix}'.strip()
        )
    return list(dict.fromkeys(queries))


def _property_discovery_query(
    location: str,
    target_price: int,
    beds_min: int | None,
    baths_min: float | None,
    property_type: str,
    keywords: str,
) -> str:
    criteria: list[str] = []
    if beds_min is not None:
        criteria.append(f"at least {beds_min} bedrooms")
    if baths_min is not None:
        criteria.append(f"at least {baths_min:g} bathrooms")
    if property_type != "any":
        criteria.append(property_type.replace("_", " "))
    if keywords:
        criteria.append(keywords.strip())
    details = ", ".join(criteria)
    return (
        f"Individual residential property listing pages for homes currently for sale in {location} "
        f"near {_format_usd(target_price)}. Return distinct detail pages with the exact street address, "
        f"asking price, bedrooms, bathrooms, and square footage"
        + (f"; prefer {details}" if details else "")
        + "."
    )


def _property_source(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower().removeprefix("www.")
    for name, config in PROPERTY_SOURCES.items():
        domain = str(config["domain"])
        if host == domain or host.endswith(f".{domain}"):
            return name
    return host or "unknown"


def _is_property_detail_url(url: str) -> bool:
    path = urllib.parse.urlsplit(url).path.lower()
    return any(marker in path for marker in PROPERTY_DETAIL_MARKERS)


def _extract_property_prices(text: str) -> list[int]:
    pattern = re.compile(
        r"\$\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]{4,8}(?:\.[0-9]+)?|[0-9]{1,3}(?:\.[0-9]+)?)\s*([kKmM]?)"
    )
    prices: list[int] = []
    for number, suffix in pattern.findall(text):
        value = float(number.replace(",", ""))
        if suffix.lower() == "k":
            value *= 1_000
        elif suffix.lower() == "m":
            value *= 1_000_000
        rounded = int(round(value))
        if 20_000 <= rounded <= 100_000_000 and rounded not in prices:
            prices.append(rounded)
    return prices


def _extract_property_address(title: str, snippet: str) -> str | None:
    candidate = re.split(r"\s+\|\s+", title, maxsplit=1)[0].strip()
    candidate = re.sub(r"\s+-\s+(?:Zillow|Realtor\.com|Redfin|Homes\.com|HAR\.com).*$", "", candidate, flags=re.I)
    candidate = re.sub(r"\s*\[(?:updated?|new|price cut)[^]]*\]\s*$", "", candidate, flags=re.I)
    if (
        re.match(r"^\d{1,6}[A-Za-z]?\s+", candidate)
        and "," in candidate
        and (re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b", candidate, flags=re.I) or candidate.count(",") >= 2)
        and len(candidate) <= 150
    ):
        return re.sub(r"\s+", " ", candidate).strip(" ,-—")

    combined = f"{title}. {snippet}"
    match = re.search(
        r"\b(\d{1,5}[A-Za-z]?\s+[A-Za-z0-9.'#\- ]{2,65}?,\s*[A-Za-z.'\- ]{2,40}?,\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?)\b",
        combined,
        flags=re.I,
    )
    if match:
        extracted = re.sub(r"\s+", " ", match.group(1)).strip(" ,-—")
        street_part = extracted.split(",", 1)[0].lower()
        if re.search(r"\b(?:acres?\s+lot|lot\s+located|located\s+at)\b", street_part):
            return None
        return extracted
    return None


def _extract_numeric_feature(text: str, pattern: str) -> float | None:
    match = re.search(pattern, text, flags=re.I)
    if not match:
        return None
    # Indexed content is untrusted. A comma-only or malformed number must not
    # abort the entire property search (or its provider failover).
    try:
        return float(match.group(1).replace(",", ""))
    except ValueError:
        return None


def _property_status(text: str) -> str:
    lowered = text.lower()
    if any(value in lowered for value in ("not for sale", "off market", "off-market", "previously sold", "was sold")):
        return "off_market"
    if "pending" in lowered:
        return "pending"
    if "contingent" in lowered:
        return "contingent"
    if any(value in lowered for value in ("active", "for sale", "new listing", "listed for")):
        return "active_or_for_sale"
    return "unknown"


def _property_type(text: str) -> str | None:
    lowered = text.lower().replace("-", " ")
    if any(value in lowered for value in ("vacant land", "land for sale", "acres lot", "acre lot")):
        return "land"
    if any(value in lowered for value in ("multi family", "duplex", "triplex", "fourplex")):
        return "multi_family"
    if "townhouse" in lowered or "townhome" in lowered:
        return "townhouse"
    if "condo" in lowered:
        return "condo"
    if "single family" in lowered or "singlefamily" in lowered:
        return "single_family"
    return None


def _normalize_address(address: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", " ", address.lower()).strip()
    replacements = {
        " street ": " st ",
        " road ": " rd ",
        " avenue ": " ave ",
        " boulevard ": " blvd ",
        " drive ": " dr ",
        " lane ": " ln ",
        " court ": " ct ",
        " trail ": " trl ",
        " circle ": " cir ",
        " parkway ": " pkwy ",
    }
    padded = f" {normalized} "
    for source, target in replacements.items():
        padded = padded.replace(source, target)
    return padded.strip()


def _location_matches(address: str, location: str) -> bool:
    address_tokens = set(_tokenize(address))
    location_tokens = [
        token
        for token in _tokenize(location)
        if len(token) >= 3 and token not in {"the", "and", "county", "metro", "area", "usa"}
    ]
    numeric_tokens = [token for token in _tokenize(location) if token.isdigit() and len(token) == 5]
    if numeric_tokens:
        return any(token in address_tokens for token in numeric_tokens)
    return not location_tokens or location_tokens[0] in address_tokens


def _parse_property_candidate(raw: dict[str, Any], target_price: int) -> dict[str, Any] | None:
    title = str(raw.get("title") or "").strip()
    snippet = re.sub(r"\s+", " ", str(raw.get("snippet") or "")).strip()
    url = str(raw.get("url") or "")
    combined = f"{title}. {snippet}"
    address = _extract_property_address(title, snippet)
    detail_url = _is_property_detail_url(url)
    if not address or not detail_url:
        return None
    prices = _extract_property_prices(combined)
    if not prices:
        return None
    price = min(prices, key=lambda value: abs(value - target_price))
    status = _property_status(combined)
    beds = _extract_numeric_feature(combined, r"\b(\d+(?:\.\d+)?)\s*(?:bds?|beds?|bedrooms?|bd)\b")
    baths = _extract_numeric_feature(combined, r"\b(\d+(?:\.\d+)?)\s*(?:ba|baths?|bathrooms?)\b")
    sqft_value = _extract_numeric_feature(combined, r"\b(\d[\d,]*)\s*(?:sq\.?\s*ft\.?|sqft|square feet)\b")
    sqft = int(sqft_value) if sqft_value is not None else None
    source = _property_source(url)
    id_match = re.search(r"/(\d+)_zpid\b", url)
    if not id_match:
        id_match = re.search(r"\bMLS\s*#?\s*([A-Za-z0-9-]+)", combined, flags=re.I)

    confidence = 0.15 + 0.25 + 0.2 + 0.1
    confidence += 0.05 if beds is not None else 0.0
    confidence += 0.05 if baths is not None else 0.0
    confidence += 0.05 if sqft is not None else 0.0
    confidence += 0.1 if status == "active_or_for_sale" else 0.0
    confidence -= 0.1 if len(prices) > 1 else 0.0
    confidence = round(max(0.0, min(confidence, 1.0)), 3)
    delta = abs(price - target_price)
    return {
        "address": address,
        "price": price,
        "price_display": _format_usd(price),
        "target_price_delta": delta,
        "target_price_delta_percent": round((delta / target_price) * 100, 2),
        "beds": int(beds) if beds is not None and beds.is_integer() else beds,
        "baths": int(baths) if baths is not None and baths.is_integer() else baths,
        "sqft": sqft,
        "property_type": _property_type(combined),
        "status": status,
        "source": source,
        "url": url,
        "listing_id": id_match.group(1) if id_match else None,
        "snippet": snippet,
        "published_date": raw.get("published_date"),
        "confidence": confidence,
        "price_observations": prices,
        "source_matches": [{"source": source, "url": url}],
        "verification": "search_index_only",
    }


def _merge_property_candidates(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        key = _normalize_address(candidate["address"])
        existing = merged.get(key)
        if existing is None:
            merged[key] = copy.deepcopy(candidate)
            continue
        matches = existing["source_matches"] + candidate["source_matches"]
        unique_matches = {(item["source"], item["url"]): item for item in matches}
        better = max(
            (existing, candidate),
            key=lambda item: (item["confidence"], -item["target_price_delta"]),
        )
        replacement = copy.deepcopy(better)
        replacement["source_matches"] = list(unique_matches.values())
        merged[key] = replacement
    return list(merged.values())


def _defaults():
    return {'exa': EXA_API_KEY, 'tavily': TAVILY_API_KEY, 'default': PROPERTY_SEARCH_PROVIDER,
            'general': os.getenv('GENERAL_SEARCH_PROVIDER', 'auto').strip().lower()}


def _credentials():
    return pv.current.get() or _defaults()


def _configured_property_provider(requested: str) -> str:
    provider = requested.lower().strip()
    if provider not in {"auto", "exa", "tavily", "searxng"}:
        raise ValueError("provider must be one of: auto, exa, tavily, searxng")
    if provider != "auto":
        return provider
    exa, tavily = _credentials()['exa'], _credentials()['tavily']
    if exa and tavily:
        return "balanced"
    if exa:
        return "exa"
    if tavily:
        return "tavily"
    return "searxng"


def _property_provider_order(requested: str) -> list[str]:
    """Balance only auto mode; explicit providers remain deterministic overrides."""
    configured = _configured_property_provider(requested)
    if configured == "balanced":
        return ["exa", "tavily"] if next(_property_provider_counter) % 2 == 0 else ["tavily", "exa"]
    return [configured]


def _has_usable_property_candidates(
    candidates: list[dict[str, Any]], target_price: int, location: str,
    strict_location: bool, include_pending: bool, beds_min: int | None,
    baths_min: float | None, requested_type: str,
) -> bool:
    """Don't accept a search-index hit if all its listings fail the existing filters."""
    for raw in candidates:
        if not _is_property_detail_url(raw.get("url", "")):
            continue
        candidate = _parse_property_candidate(raw, target_price)
        if candidate is None or candidate["status"] == "off_market":
            continue
        if not include_pending and candidate["status"] in {"pending", "contingent"}:
            continue
        if strict_location and not _location_matches(candidate["address"], location):
            continue
        if beds_min is not None and candidate["beds"] is not None and candidate["beds"] < beds_min:
            continue
        if baths_min is not None and candidate["baths"] is not None and candidate["baths"] < baths_min:
            continue
        if requested_type != "any" and candidate["property_type"] is not None and candidate["property_type"] != requested_type:
            continue
        return True
    return False


def _provider_result(
    title: Any,
    url: Any,
    snippet: Any,
    published_date: Any,
    provider: str,
    query: str,
    score: Any = None,
) -> dict[str, Any] | None:
    normalized_url = _normalize_url(str(url or ""))
    if not normalized_url.startswith(("http://", "https://")):
        return None
    try:
        numeric_score = float(score) if score is not None else 0.0
    except (TypeError, ValueError):
        numeric_score = 0.0
    return {
        "title": str(title or normalized_url),
        "url": normalized_url,
        "snippet": str(snippet or "")[:12000],
        "published_date": published_date,
        "engines": [provider],
        "source_queries": [query],
        "rrf_raw": numeric_score,
        "rrf_score": numeric_score,
    }


async def _retrieve_property_exa(query: str, domains: list[str], max_results: int) -> list[dict[str, Any]]:
    key = _credentials()['exa']
    if not key:
        raise RuntimeError("EXA_API_KEY is not configured")
    pv.reserve('exa')
    payload = {
        "query": query,
        "type": "auto",
        "numResults": min(max(max_results * 4, 20), 100),
        "includeDomains": domains,
        "userLocation": "US",
        "contents": {
            "highlights": {
                "query": "street address asking price bedrooms bathrooms square feet listing status",
                "maxCharacters": 3000,
            }
        },
    }
    async with httpx.AsyncClient(timeout=PROPERTY_PROVIDER_TIMEOUT, trust_env=False) as client:
        response = await client.post(
            "https://api.exa.ai/search",
            headers={"x-api-key": key, "Content-Type": "application/json"},
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
    normalized: list[dict[str, Any]] = []
    for item in data.get("results") or []:
        highlights = item.get("highlights") or []
        snippet = " ... ".join(str(value) for value in highlights if value)
        if not snippet:
            snippet = str(item.get("text") or "")
        result = _provider_result(
            item.get("title"),
            item.get("url") or item.get("id"),
            snippet,
            item.get("publishedDate"),
            "exa",
            query,
            item.get("score"),
        )
        if result is not None:
            normalized.append(result)
    return normalized


async def _retrieve_property_tavily(query: str, domains: list[str], max_results: int) -> list[dict[str, Any]]:
    key = _credentials()['tavily']
    if not key:
        raise RuntimeError("TAVILY_API_KEY is not configured")
    pv.reserve('tavily')
    payload = {
        "query": query,
        "search_depth": "advanced",
        "chunks_per_source": 3,
        "max_results": min(max(max_results * 2, 10), 20),
        "topic": "general",
        "include_answer": False,
        "include_raw_content": "text",
        "include_domains": domains,
        "country": "united states",
        "safe_search": True,
    }
    async with httpx.AsyncClient(timeout=PROPERTY_PROVIDER_TIMEOUT, trust_env=False) as client:
        response = await client.post(
            "https://api.tavily.com/search",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
        )
        response.raise_for_status()
        data = response.json()
    normalized: list[dict[str, Any]] = []
    for item in data.get("results") or []:
        snippet = item.get("raw_content") or item.get("content") or ""
        result = _provider_result(
            item.get("title"),
            item.get("url"),
            snippet,
            item.get("published_date"),
            "tavily",
            query,
            item.get("score"),
        )
        if result is not None:
            normalized.append(result)
    return normalized


async def _retrieve_property_raw(
    queries: list[str],
    domains: list[str],
    time_range: str | None,
    language: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run small waves so upstream engines do not see a burst of ten queries."""
    merged: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for offset in range(0, len(queries), 2):
        batch = queries[offset : offset + 2]
        candidates, batch_warnings = await _retrieve_candidates(
            queries=batch,
            pages=1,
            topic="general",
            time_range=time_range,
            language=language,
            safe_search=1,
            include_domains=domains,
            exclude_domains=[],
            max_candidates=MAX_PROPERTY_CANDIDATES,
        )
        warnings.extend(batch_warnings)
        for candidate in candidates:
            key = _dedupe_key(candidate["url"])
            existing = merged.get(key)
            if existing is None:
                merged[key] = candidate
                continue
            existing["engines"] = sorted(set(existing.get("engines", []) + candidate.get("engines", [])))
            existing["source_queries"] = sorted(set(existing.get("source_queries", []) + candidate.get("source_queries", [])))
            if len(candidate.get("snippet", "")) > len(existing.get("snippet", "")):
                existing["snippet"] = candidate["snippet"]
            if not existing.get("published_date") and candidate.get("published_date"):
                existing["published_date"] = candidate["published_date"]
        if offset + 2 < len(queries):
            await asyncio.sleep(0.4)
    return list(merged.values())[:MAX_PROPERTY_CANDIDATES], list(dict.fromkeys(warnings))


async def _handle_property_search(args: dict[str, Any]) -> list[TextContent]:
    started = time.perf_counter()
    location = str(args["location"]).strip()
    if not location:
        raise ValueError("location must not be empty")
    target_price = int(round(float(args["target_price"])))
    if target_price < 20_000:
        raise ValueError("target_price must be at least 20000")
    max_results = max(1, min(int(args.get("max_results", 10)), 20))
    price_window_percent = max(1.0, min(float(args.get("price_window_percent", 25)), 100.0))
    beds_min = int(args["beds_min"]) if args.get("beds_min") is not None else None
    baths_min = float(args["baths_min"]) if args.get("baths_min") is not None else None
    requested_type = str(args.get("property_type", "any"))
    keywords = str(args.get("keywords", "")).strip()
    strict_location = bool(args.get("strict_location", True))
    include_pending = bool(args.get("include_pending", True))
    expand_if_needed = bool(args.get("expand_if_needed", True))
    time_range = args.get("time_range")
    language = str(args.get("language", "en-US"))
    source_names = [str(value) for value in args.get("sources", list(PROPERTY_SOURCES))]
    source_names = [value for value in source_names if value in PROPERTY_SOURCES]
    if not source_names:
        raise ValueError(f"sources must contain at least one of: {', '.join(PROPERTY_SOURCES)}")
    provider_requested = str(args.get('provider', _credentials()['default'])).strip().lower()

    queries = _property_search_queries(
        location,
        target_price,
        source_names,
        beds_min,
        baths_min,
        requested_type,
        keywords,
    )
    discovery_query = _property_discovery_query(
        location,
        target_price,
        beds_min,
        baths_min,
        requested_type,
        keywords,
    )
    domains = [str(PROPERTY_SOURCES[name]["domain"]) for name in source_names]
    cache_key = json.dumps(
        {
            "strict_location": strict_location,
            "include_pending": include_pending,
            "provider_requested": provider_requested,
            "partition": pv.partition(_credentials()),
            "query": discovery_query,
            "queries": queries,
            "domains": domains,
            "time_range": time_range,
            "language": language,
            "max_results": max_results,
        },
        sort_keys=True,
    )
    cached = await property_cache.get(cache_key)
    if cached is None:
        provider_order = _property_provider_order(provider_requested)
        warnings: list[str] = []
        provider_used = provider_order[0]
        raw_candidates: list[dict[str, Any]] = []
        for provider in provider_order:
            if provider == "searxng":
                break
            try:
                candidates = await (
                    _retrieve_property_exa(discovery_query, domains, max_results)
                    if provider == "exa" else
                    _retrieve_property_tavily(discovery_query, domains, max_results)
                )
            except Exception as exc:
                # Log exception type, never third-party response bodies or credentials.
                warnings.append(f"{provider} property search failed: {type(exc).__name__}; trying fallback")
                continue
            if _has_usable_property_candidates(
                candidates, target_price, location, strict_location, include_pending,
                beds_min, baths_min, requested_type,
            ):
                raw_candidates = candidates
                provider_used = provider
                break
            warnings.append(f"{provider} returned no usable listings; trying fallback")
        if not raw_candidates:
            provider_used = "searxng"
            raw_candidates, searx_warnings = await _retrieve_property_raw(queries, domains, time_range, language)
            warnings.extend(searx_warnings)
        cache_hit = False
        provider_first = provider_order[0]
        if raw_candidates:
            await property_cache.set(
                cache_key,
                {"candidates": raw_candidates, "warnings": warnings, "provider_used": provider_used,
                 "provider_first": provider_order[0]},
            )
    else:
        raw_candidates = cached["candidates"]
        warnings = cached["warnings"]
        provider_used = cached["provider_used"]
        provider_first = cached["provider_first"]
        cache_hit = True

    parse_rejections = {"not_detail_page": 0, "address_missing": 0, "price_missing": 0}
    parsed: list[dict[str, Any]] = []
    for raw in raw_candidates:
        if not _is_property_detail_url(raw.get("url", "")):
            parse_rejections["not_detail_page"] += 1
            continue
        if not _extract_property_address(str(raw.get("title") or ""), str(raw.get("snippet") or "")):
            parse_rejections["address_missing"] += 1
            continue
        if not _extract_property_prices(f"{raw.get('title', '')} {raw.get('snippet', '')}"):
            parse_rejections["price_missing"] += 1
            continue
        candidate = _parse_property_candidate(raw, target_price)
        if candidate is not None:
            parsed.append(candidate)
    filtered: list[dict[str, Any]] = []
    excluded_counts = {"off_market": 0, "location": 0, "beds": 0, "baths": 0, "property_type": 0}
    for candidate in parsed:
        if candidate["status"] == "off_market" or (not include_pending and candidate["status"] in {"pending", "contingent"}):
            excluded_counts["off_market"] += 1
            continue
        if strict_location and not _location_matches(candidate["address"], location):
            excluded_counts["location"] += 1
            continue
        if beds_min is not None and candidate["beds"] is not None and candidate["beds"] < beds_min:
            excluded_counts["beds"] += 1
            continue
        if baths_min is not None and candidate["baths"] is not None and candidate["baths"] < baths_min:
            excluded_counts["baths"] += 1
            continue
        if requested_type != "any" and candidate["property_type"] is not None and candidate["property_type"] != requested_type:
            excluded_counts["property_type"] += 1
            continue
        candidate["criteria"] = {
            "location": "matched" if _location_matches(candidate["address"], location) else "unverified",
            "beds_min": "matched" if beds_min is None or (candidate["beds"] is not None and candidate["beds"] >= beds_min) else "unverified",
            "baths_min": "matched" if baths_min is None or (candidate["baths"] is not None and candidate["baths"] >= baths_min) else "unverified",
            "property_type": "matched" if requested_type == "any" or candidate["property_type"] == requested_type else "unverified",
        }
        filtered.append(candidate)

    deduplicated = _merge_property_candidates(filtered)
    deduplicated.sort(key=lambda item: (item["target_price_delta"], -item["confidence"]))
    inside_window = [item for item in deduplicated if item["target_price_delta_percent"] <= price_window_percent]
    outside_window = [item for item in deduplicated if item["target_price_delta_percent"] > price_window_percent]
    selected = inside_window[:max_results]
    if expand_if_needed and len(selected) < max_results:
        selected.extend(outside_window[: max_results - len(selected)])
    for rank, candidate in enumerate(selected, 1):
        candidate["rank"] = rank
        candidate["outside_requested_price_window"] = candidate["target_price_delta_percent"] > price_window_percent

    if len(selected) < max_results:
        warnings.append(
            f"Only {len(selected)} safely attributable listing candidates were found for the requested {max_results}; "
            "the tool did not invent or split facts from category-page snippets."
        )

    checked_at = datetime.now(timezone.utc).isoformat()
    return _json_content({
        "location": location,
        "target_price": target_price,
        "target_price_display": _format_usd(target_price),
        "results": selected,
        "data_quality": {
            "verification": "search_index_only",
            "checked_at": checked_at,
            "live_mls_verified": False,
            "inventory_complete": False,
            "requested_count_met": len(selected) >= max_results,
            "disclosure": (
                "Candidates were reconstructed from public search-index snippets. Price, availability, status, and property facts may be stale or incomplete; "
                "a licensed real estate professional should verify them against the MLS or listing source."
            ),
        },
        "agent_guidance": {
            "presentation": "Present the ranked candidates directly as a useful starting list; do not redirect the visitor away as the only answer.",
            "disclosure": "Briefly say these are search-index matches and that availability should be verified.",
            "follow_up": "Verify availability and listing details with a local real estate professional.",
        },
        "meta": {
            "provider_requested": provider_requested,
            "provider_used": provider_used,
            "provider_first": provider_first,
            "sources": source_names,
            "queries_run": 1 if provider_used in {"exa", "tavily"} else len(queries),
            "cache_hit": cache_hit,
            "raw_candidate_count": len(raw_candidates),
            "parsed_listing_count": len(parsed),
            "deduplicated_listing_count": len(deduplicated),
            "returned_count": len(selected),
            "price_window_percent": price_window_percent,
            "excluded": excluded_counts,
            "parse_rejections": parse_rejections,
            "warnings": warnings,
            "latency_ms": round((time.perf_counter() - started) * 1000),
        },
    })


async def _render_document(url: str, wait_ms: int, timeout_s: int) -> dict[str, Any]:
    await _assert_public_url(url)
    from playwright.async_api import async_playwright

    async with browser_semaphore:
        async with async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(headless=True, chromium_sandbox=True)
            except Exception as exc:
                raise RuntimeError(
                    "Sandboxed Chromium could not start. Use web_fetch for static HTML "
                    "or run the browser on a sandbox-compatible host."
                ) from exc
            try:
                context = await browser.new_context(
                    user_agent=BROWSER_HEADERS["User-Agent"],
                    service_workers="block",
                    accept_downloads=False,
                )
                page = await context.new_page()

                async def route_handler(route: Any) -> None:
                    request = route.request
                    if request.resource_type in {"image", "media", "font"}:
                        await route.abort()
                        return
                    parsed = urllib.parse.urlsplit(request.url)
                    if parsed.scheme not in {"http", "https"}:
                        if parsed.scheme in {"data", "blob"}:
                            await route.continue_()
                        else:
                            await route.abort()
                        return
                    try:
                        if request.method != "GET":
                            await route.abort()
                            return
                        payload = await _safe_get(request.url, timeout_s)
                        if payload.final_url != request.url:
                            # Do not let Chromium follow an unintercepted redirect.
                            await route.abort()
                        else:
                            await route.fulfill(status=200, content_type=payload.content_type, body=payload.body)
                    except Exception:
                        await route.abort()

                await context.route_web_socket("**/*", lambda ws: ws.close())
                await context.route("**/*", route_handler)
                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
                if wait_ms:
                    await page.wait_for_timeout(wait_ms)
                try:
                    await page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
                final_url = page.url
                await _assert_public_url(final_url)
                html = await page.content()
            finally:
                await browser.close()
    return await asyncio.to_thread(_extract_html, html, final_url)


async def _handle_extract(args: dict[str, Any]) -> list[TextContent]:
    urls = [str(value) for value in args["urls"]][:10]
    if not urls:
        raise ValueError("urls must contain at least one URL")
    query = str(args.get("query", "")).strip()
    chunks_per_source = max(1, min(int(args.get("chunks_per_source", 3)), 5))
    render_js = bool(args.get("render_js", False))
    timeout = max(5, min(int(args.get("timeout", 30)), 90))

    async def extract_one(url: str) -> dict[str, Any]:
        try:
            document = await _render_document(url, 1500, timeout) if render_js else await _fetch_document(url, timeout)
            result = {key: value for key, value in document.items() if key != "content"}
            if query:
                result["chunks"] = await asyncio.to_thread(_select_relevant_chunks, query, document.get("content", ""), chunks_per_source)
            else:
                result["content"] = document.get("content", "")[:30000]
            return result
        except Exception as exc:
            return {"url": url, "error": f"{type(exc).__name__}: {exc}"}

    started = time.perf_counter()
    documents = await asyncio.gather(*[extract_one(url) for url in urls])
    return _json_content({"results": documents, "latency_ms": round((time.perf_counter() - started) * 1000)})


async def _handle_research(args: dict[str, Any]) -> list[TextContent]:
    """Search and perform a bounded breadth-first crawl of relevant pages."""
    started = time.perf_counter()
    query = str(args["query"]).strip()
    if not query:
        raise ValueError("query must not be empty")

    max_sources = max(1, min(int(args.get("max_sources", 5)), 10))
    max_pages = max(1, min(int(args.get("max_pages", 8)), 20))
    max_depth = max(0, min(int(args.get("max_depth", 1)), 3))
    links_per_page = max(1, min(int(args.get("links_per_page", 4)), 10))
    chunks_per_page = max(1, min(int(args.get("chunks_per_page", 2)), 5))
    timeout = max(5, min(int(args.get("timeout", 30)), 90))
    render_js = bool(args.get("render_js", False))
    same_domain_only = bool(args.get("same_domain_only", True))
    include_answer = bool(args.get("include_answer", False))
    search_depth = str(args.get("search_depth", "advanced"))
    context = dict(_clock(), freshness_requested=bool(_FRESH.search(query)))
    time_range = args.get("time_range")
    supplied_urls = [str(value).strip() for value in args.get("start_urls", []) if str(value).strip()][:5]

    warnings: list[str] = []
    seed_urls: list[str] = []
    for url in supplied_urls:
        normalized = _normalize_url(url)
        if _dedupe_key(normalized) not in {_dedupe_key(existing) for existing in seed_urls}:
            seed_urls.append(normalized)

    seed_meta = {}
    try:
        search_response = await _handle_search({
            **({"provider": args["provider"]} if "provider" in args else {}),
            "query": query,
            "max_results": max_sources,
            "search_depth": search_depth,
            "time_range": time_range,
            "include_content": False,
            "include_answer": False,
        })
        search_payload = json.loads(search_response[0].text)
        context = search_payload.get("search_context", context)
        seed_meta = search_payload.get("meta", {})
        warnings.extend(seed_meta.get("warnings", []))
        for result in search_payload.get("results", []):
            url = result.get("url")
            if url and _dedupe_key(url) not in {_dedupe_key(existing) for existing in seed_urls}:
                seed_urls.append(url)
    except Exception as exc:
        warnings.append(f"Seed search failed: {type(exc).__name__}: {exc}")

    queue: list[dict[str, Any]] = [
        {"url": url, "depth": 0, "root_url": url, "discovered_from": None}
        for url in seed_urls[: max_sources + len(supplied_urls)]
    ]
    visited: set[str] = set()
    pages: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    attempted = 0

    while queue and attempted < max_pages:
        item = queue.pop(0)
        url = item["url"]
        key = _dedupe_key(url)
        if key in visited:
            continue
        visited.add(key)
        attempted += 1
        try:
            document = (
                await _render_document(url, 1200, timeout)
                if render_js
                else await _fetch_document(url, timeout)
            )
            content = document.get("content", "")
            highlights = await asyncio.to_thread(
                _select_relevant_chunks, query, content, chunks_per_page
            )
            relevance = max((float(chunk.get("score", 0)) for chunk in highlights), default=0.0)
            final_url = document.get("canonical_url") or document.get("url") or url
            pages.append({
                "url": final_url,
                "title": document.get("title") or final_url,
                "description": document.get("description"),
                "author": document.get("author"),
                "published_date": document.get("published_date"),
                "content_type": document.get("content_type"),
                "depth": item["depth"],
                "discovered_from": item["discovered_from"],
                "highlights": highlights,
                "score": round(relevance, 4),
            })

            if item["depth"] >= max_depth:
                continue
            candidates = _crawlable_links(content, final_url)
            if same_domain_only:
                candidates = [candidate for candidate in candidates if _same_site(candidate, item["root_url"])]
            candidates.sort(key=lambda candidate: _link_query_score(query, candidate), reverse=True)
            for candidate in candidates[:links_per_page]:
                if _dedupe_key(candidate) not in visited:
                    queue.append({
                        "url": candidate,
                        "depth": item["depth"] + 1,
                        "root_url": item["root_url"],
                        "discovered_from": final_url,
                    })
        except Exception as exc:
            failures.append({"url": url, "error": f"{type(exc).__name__}: {exc}"})

    pages.sort(key=lambda page: page["score"], reverse=True)
    answer, answer_type = None, None
    if include_answer and pages:
        answer, answer_type = await _answer_or_excerpts(query, pages[:10], warnings)
    if queue and attempted >= max_pages:
        warnings.append(f"Crawl stopped at the configured {max_pages}-page attempt limit")
    if not pages:
        warnings.append("No pages were successfully extracted")

    return _json_content({
        "query": query,
        "search_context": context,
        "results": pages,
        "answer": answer,
        "meta": {
            "strategy": "bounded_breadth_first",
            "backend": seed_meta.get("backend"),
            "attempted": seed_meta.get("attempted", []),
            "cache_hit": seed_meta.get("cache_hit", False),
            "answer_type": answer_type,
            "seed_count": len(seed_urls),
            "pages_attempted": attempted,
            "pages_crawled": len(pages),
            "max_pages": max_pages,
            "max_depth": max_depth,
            "same_domain_only": same_domain_only,
            "render_js": render_js,
            "failures": failures,
            "warnings": warnings,
            "latency_ms": round((time.perf_counter() - started) * 1000),
        },
    })


async def _handle_fetch(args: dict[str, Any]) -> list[TextContent]:
    timeout = max(5, min(int(args.get("timeout", 30)), 90))
    max_chars = max(1000, min(int(args.get("max_chars", 20000)), 50000))
    document = await _fetch_document(str(args["url"]), timeout)
    result = copy.deepcopy(document)
    result["content"] = result.get("content", "")[:max_chars]
    result["truncated"] = len(document.get("content", "")) > max_chars
    return _json_content(result)


async def _handle_fetch_js(args: dict[str, Any]) -> list[TextContent]:
    wait_ms = max(0, min(int(args.get("wait_ms", 2500)), 15000))
    timeout = max(10, min(int(args.get("timeout", 30)), 90))
    max_chars = max(1000, min(int(args.get("max_chars", 20000)), 50000))
    document = await _render_document(str(args["url"]), wait_ms, timeout)
    document["content"] = document.get("content", "")[:max_chars]
    return _json_content(document)


def _article_response(document: dict[str, Any], max_chars: int, source_kind: str) -> dict[str, Any]:
    content = str(document.get("content") or "")
    access_status = document.get("access_status")
    indicators = list(document.get("access_indicators") or [])
    if not access_status:
        access_status = "accessible" if content else "no_article_content"
        if not content:
            indicators.append("no readable content was found in the supplied document")
    return {
        "source_url": document.get("canonical_url") or document.get("url") or None,
        "requested_url": document.get("url") or None,
        "title": document.get("title") or "",
        "byline": document.get("author"),
        "published_date": document.get("published_date"),
        "excerpt": document.get("description"),
        "lead_image": document.get("lead_image"),
        "content_type": document.get("content_type"),
        "page_count": document.get("page_count"),
        "content": content[:max_chars],
        "access_status": access_status,
        "access_indicators": indicators,
        "output_truncated": len(content) > max_chars,
        "source_kind": source_kind,
        "extraction_method": document.get("extraction_method") or (
            "pypdf" if document.get("content_type") == "application/pdf" else "provided_text"
        ),
        "policy": (
            "The tool reports only content returned by the requested URL or supplied by the user. "
            "It does not use archives, alternate URLs, credentials, or other methods to bypass access controls."
        ),
    }


async def _handle_authorized_article(args: dict[str, Any]) -> list[TextContent]:
    """Produce Reader-like output from an ordinary authorized fetch or supplied content."""
    url = str(args.get("url") or "").strip()
    supplied = args.get("provided_content")
    if bool(url) == (supplied is not None):
        raise ValueError("Provide exactly one of url or provided_content")

    timeout = max(5, min(int(args.get("timeout", 30)), 90))
    max_chars = max(1000, min(int(args.get("max_chars", 30000)), 50000))
    render_js = bool(args.get("render_js", False))

    if url:
        try:
            document = (
                await _render_document(url, max(0, min(int(args.get("wait_ms", 2500)), 15000)), timeout)
                if render_js
                else await _fetch_document(url, timeout, use_cache=False)
            )
            return _json_content(_article_response(document, max_chars, "authorized_url"))
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if status_code in {401, 403}:
                access_status = "access_denied"
            elif status_code == 402:
                access_status = "payment_required"
            elif status_code == 429:
                access_status = "rate_limited"
            else:
                access_status = "fetch_failed"
            return _json_content({
                "source_url": url,
                "content": "",
                "access_status": access_status,
                "http_status": status_code,
                "access_indicators": [f"origin returned HTTP {status_code}"],
                "output_truncated": False,
                "source_kind": "authorized_url",
                "policy": "No alternate source or bypass was attempted.",
            })

    provided_type = str(args.get("provided_content_type", "html")).lower()
    source_url = str(args.get("source_url") or "").strip()
    content_value = str(supplied)
    if provided_type == "html":
        if len(content_value.encode("utf-8")) > MAX_HTML_BYTES:
            raise ValueError(f"Provided HTML exceeds the {MAX_HTML_BYTES // (1024 * 1024)} MB size limit")
        document = await asyncio.to_thread(_extract_html, content_value, source_url)
    elif provided_type == "text":
        document = {
            "url": source_url or None,
            "title": str(args.get("title") or ""),
            "author": str(args.get("byline") or "") or None,
            "published_date": None,
            "content_type": "text/plain",
            "content": content_value[:MAX_INTERNAL_TEXT],
            "access_status": "user_provided",
            "access_indicators": [],
            "extraction_method": "provided_text",
        }
    elif provided_type == "pdf_base64":
        try:
            pdf_bytes = base64.b64decode(content_value, validate=True)
        except Exception as exc:
            raise ValueError("provided_content is not valid base64 PDF data") from exc
        if len(pdf_bytes) > MAX_PDF_BYTES:
            raise ValueError(f"Provided PDF exceeds the {MAX_PDF_BYTES // (1024 * 1024)} MB size limit")
        if not pdf_bytes.startswith(b"%PDF-"):
            raise ValueError("provided_content does not have a PDF signature")
        document = await asyncio.to_thread(_extract_pdf, pdf_bytes, source_url)
        document["access_status"] = "user_provided"
        document["access_indicators"] = []
    else:
        raise ValueError("provided_content_type must be html, text, or pdf_base64")
    return _json_content(_article_response(document, max_chars, "user_provided"))


async def _handle_archive(args: dict[str, Any]) -> list[TextContent]:
    original = str(args["url"])
    await _assert_public_url(original)
    timestamp = str(args.get("timestamp", "")).strip()
    if timestamp and not re.fullmatch(r"\d{4,14}", timestamp):
        raise ValueError("timestamp must contain 4-14 digits in Wayback timestamp format")
    archive_url = f"https://web.archive.org/web/{timestamp}/{original}" if timestamp else f"https://web.archive.org/web/{original}"
    document = await _fetch_document(archive_url, 45, use_cache=False)
    document["archived_original_url"] = original
    return _json_content(document)


def _youtube_id(value: str) -> str | None:
    patterns = [
        r"(?:youtube\.com/watch\?v=|youtu\.be/|youtube\.com/embed/|youtube\.com/shorts/)([A-Za-z0-9_-]{11})",
        r"youtube\.com/watch\?.*?[&?]v=([A-Za-z0-9_-]{11})",
    ]
    for pattern in patterns:
        match = re.search(pattern, value)
        if match:
            return match.group(1)
    return value if re.fullmatch(r"[A-Za-z0-9_-]{11}", value) else None


async def _handle_youtube(args: dict[str, Any]) -> list[TextContent]:
    video_id = _youtube_id(str(args["url"]))
    if not video_id:
        raise ValueError("Could not extract a YouTube video ID")
    include_timestamps = bool(args.get("include_timestamps", False))
    from youtube_transcript_api import YouTubeTranscriptApi

    transcript = await asyncio.to_thread(YouTubeTranscriptApi().fetch, video_id)
    if include_timestamps:
        content = " ".join(f"[{int(item.start) // 60:02d}:{int(item.start) % 60:02d}] {item.text}" for item in transcript)
    else:
        content = " ".join(item.text for item in transcript)
    return _json_content({"video_id": video_id, "content": content[:50000], "truncated": len(content) > 50000})


def _clock():
    now = datetime.now(ZoneInfo(os.getenv('SEARCH_TIMEZONE') or 'UTC'))
    return dict(current_date=now.date().isoformat(), day_of_week=now.strftime('%A'),
                current_year=now.year, timezone=str(now.tzinfo),
                local_datetime=now.isoformat(timespec='seconds'), source='system_clock')


_FRESH = re.compile(r'\b(latest|current|currently|newest|today|right now|most recent)\b', re.I)


def _companion(query):
    if not _FRESH.search(query) or not re.search(r'\b(?:ios|ipados|macos|android|windows|ubuntu|python|chrome|firefox)\b', query, re.I):
        return None
    if re.search(r'\b(?:as of|in|from|before|after|during|for|since|history|historical|beta|security|patch|lts)\b|[":/]', query, re.I):
        return None
    years = re.findall(r'\b20\d\d\b', query)
    if len(years) != 1 or int(years[0]) >= _clock()['current_year']:
        return None
    base = re.sub(r'\b20\d\d\b', '', query)
    base = re.sub(r'\b(ios|ipados|macos|android|windows|ubuntu|python|chrome|firefox)\s+v?\d+(?:\.\d+)*\b', r'\1', base, flags=re.I)
    return ' '.join(base.split()) + ' official stable release'


@server.list_tools()
async def list_tools() -> list[Tool]:
    guidance = (f"Server date at tool discovery: {_clock()['current_date']} ({_clock()['timezone']}). "
                "For latest/current questions use get_current_datetime, then search without guessed dates or version numbers. Verify official release notes. ")
    tools = [
        Tool(name='get_current_datetime',
             description='Read the live server clock and timezone for today, now, or latest questions. No web request needed.',
             inputSchema={'type':'object', 'properties':{}, 'additionalProperties':False}),
        Tool(
            name="property_search",
            description=(
                "Search and rank US property-listing candidates near a target price using public search indexes. "
                "Use this to present useful homes directly instead of telling a visitor to leave for Zillow or another portal. "
                "Extracts address, price, beds, baths, square footage, status, and source; removes off-market results, "
                "deduplicates the same address, and ranks by price proximity. Results are discovery leads, not live MLS data, "
                "so disclose that availability needs realtor verification before relying on the results."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "minLength": 2,
                        "description": "US city/state, ZIP code, or area, for example 'Denver, CO' or '80202'",
                    },
                    "target_price": {
                        "type": "number",
                        "minimum": 20000,
                        "description": "Target purchase price in USD",
                    },
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 20, "default": 10},
                    "price_window_percent": {
                        "type": "number",
                        "minimum": 1,
                        "maximum": 100,
                        "default": 25,
                        "description": "Preferred maximum percentage above or below target price",
                    },
                    "beds_min": {"type": "integer", "minimum": 0, "maximum": 20},
                    "baths_min": {"type": "number", "minimum": 0, "maximum": 20},
                    "property_type": {
                        "type": "string",
                        "enum": ["any", "single_family", "condo", "townhouse", "land", "multi_family"],
                        "default": "any",
                    },
                    "keywords": {
                        "type": "string",
                        "description": "Optional neutral property features such as pool, acreage, garage, or new construction",
                    },
                    "sources": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["zillow", "realtor", "redfin", "homes", "har"]},
                        "minItems": 1,
                        "maxItems": 5,
                        "default": ["zillow", "realtor", "redfin", "homes", "har"],
                    },
                    "provider": {
                        "type": "string",
                        "enum": ["auto", "exa", "tavily", "searxng"],
                        "description": (
                            "Omit to use the server preference. Explicit auto balances Exa and Tavily when configured, then falls back to SearXNG."
                        ),
                    },
                    "strict_location": {
                        "type": "boolean",
                        "default": True,
                        "description": "Require the requested city or ZIP to appear in the parsed address",
                    },
                    "include_pending": {"type": "boolean", "default": True},
                    "expand_if_needed": {
                        "type": "boolean",
                        "default": True,
                        "description": "If too few matches fall inside the preferred price window, append the next-closest candidates",
                    },
                    "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                    "language": {"type": "string", "default": "en-US"},
                },
                "required": ["location", "target_price"],
            },
        ),
        Tool(
            name="web_search",
            description=(
                "Search the web via configured providers with SearXNG fallback. Basic mode is fast lexical/RRF search; "
                "advanced mode gathers more candidates and applies semantic reranking. Can fetch query-relevant passages "
                "and optionally return a cited answer or labeled excerpts without an LLM."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                    "max_results": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5},
                    "search_depth": {"type": "string", "enum": ["basic", "advanced"], "default": "basic"},
                    "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                    "language": {"type": "string", "default": "all"},
                    "safe_search": {"type": "integer", "minimum": 0, "maximum": 2, "default": 0},
                    "include_domains": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                    "exclude_domains": {"type": "array", "items": {"type": "string"}, "maxItems": 20},
                    "additional_queries": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
                    "auto_expand": {
                        "type": "boolean",
                        "default": True,
                        "description": "In advanced mode, add one intent-aware primary-source query",
                    },
                    "include_content": {"type": "boolean", "default": False},
                    "chunks_per_source": {"type": "integer", "minimum": 1, "maximum": 3, "default": 2},
                    "include_answer": {"type": "boolean", "default": False},
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="web_extract",
            description="Extract up to 10 public URLs concurrently. With query, returns only reranked relevant passages; otherwise returns cleaned content.",
            inputSchema={
                "type": "object",
                "properties": {
                    "urls": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 10},
                    "query": {"type": "string"},
                    "chunks_per_source": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
                    "render_js": {"type": "boolean", "default": False},
                    "timeout": {"type": "integer", "minimum": 5, "maximum": 90, "default": 30},
                },
                "required": ["urls"],
            },
        ),
        Tool(
            name="web_research",
            description=(
                "Search the web, extract the best source pages, and follow relevant links with a bounded breadth-first crawl. "
                "Returns ranked, cited passages and optional answer synthesis. Use for multi-page research; use web_search "
                "for faster result discovery and web_extract for a known list of URLs."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "minLength": 1},
                    "start_urls": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 5,
                        "description": "Optional known pages to crawl in addition to search results",
                    },
                    "max_sources": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5},
                    "max_pages": {"type": "integer", "minimum": 1, "maximum": 20, "default": 8},
                    "max_depth": {"type": "integer", "minimum": 0, "maximum": 3, "default": 1},
                    "links_per_page": {"type": "integer", "minimum": 1, "maximum": 10, "default": 4},
                    "chunks_per_page": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
                    "same_domain_only": {
                        "type": "boolean",
                        "default": True,
                        "description": "Only follow links within each seed page's site",
                    },
                    "render_js": {
                        "type": "boolean",
                        "default": False,
                        "description": "Render every attempted page with Chromium; slower and more resource intensive",
                    },
                    "search_depth": {"type": "string", "enum": ["basic", "advanced"], "default": "advanced"},
                    "time_range": {"type": "string", "enum": ["day", "week", "month", "year"]},
                    "timeout": {"type": "integer", "minimum": 5, "maximum": 90, "default": 30},
                    "include_answer": {
                        "type": "boolean",
                        "default": False,
                        "description": "Synthesize a cited answer when the optional LLM endpoint is configured",
                    },
                },
                "required": ["query"],
            },
        ),
        Tool(
            name="web_fetch",
            description="Safely fetch a public URL and return cleaned structured content. Supports HTML, text, and PDFs.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "timeout": {"type": "integer", "minimum": 5, "maximum": 90, "default": 30},
                    "max_chars": {"type": "integer", "minimum": 1000, "maximum": 50000, "default": 20000},
                },
                "required": ["url"],
            },
        ),
        Tool(
            name="web_fetch_js",
            description="Render a public JavaScript-heavy page with Chromium, then return cleaned structured content.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "wait_ms": {"type": "integer", "minimum": 0, "maximum": 15000, "default": 2500},
                    "timeout": {"type": "integer", "minimum": 10, "maximum": 90, "default": 30},
                    "max_chars": {"type": "integer", "minimum": 1000, "maximum": 50000, "default": 20000},
                },
                "required": ["url"],
            },
        ),
        Tool(
            name="extract_authorized_article",
            description=(
                "Return Reader-like article fields from an ordinarily accessible URL or user-provided HTML, text, or "
                "base64 PDF. Reports access denial, paywall signals, and possible truncation; never tries archives, "
                "alternate URLs, credentials, or other access-control bypasses. Use only for content the user may access."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Public HTTP(S) URL to fetch normally; mutually exclusive with provided_content",
                    },
                    "provided_content": {
                        "type": "string",
                        "description": "User-supplied HTML/text or base64 PDF; mutually exclusive with url",
                    },
                    "provided_content_type": {
                        "type": "string",
                        "enum": ["html", "text", "pdf_base64"],
                        "default": "html",
                    },
                    "source_url": {
                        "type": "string",
                        "description": "Optional provenance/base URL for user-provided content; it is not fetched",
                    },
                    "title": {"type": "string", "description": "Optional title for user-provided plain text"},
                    "byline": {"type": "string", "description": "Optional byline for user-provided plain text"},
                    "render_js": {
                        "type": "boolean",
                        "default": False,
                        "description": "Render the requested URL in Chromium; this does not authenticate or bypass access controls",
                    },
                    "wait_ms": {"type": "integer", "minimum": 0, "maximum": 15000, "default": 2500},
                    "timeout": {"type": "integer", "minimum": 5, "maximum": 90, "default": 30},
                    "max_chars": {"type": "integer", "minimum": 1000, "maximum": 50000, "default": 30000},
                },
            },
        ),
        Tool(
            name="web_fetch_archive",
            description="Fetch a Wayback Machine snapshot of a public URL.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "timestamp": {"type": "string", "description": "Optional 4-14 digit Wayback timestamp"},
                },
                "required": ["url"],
            },
        ),
        Tool(
            name="youtube_transcript",
            description="Fetch the caption transcript for a YouTube URL or 11-character video ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "include_timestamps": {"type": "boolean", "default": False},
                },
                "required": ["url"],
            },
        ),
    ]


    for tool in tools:
        if tool.name in {"web_search", "web_research"}:
            tool.description = guidance + (tool.description or "")
            tool.inputSchema["properties"]["provider"] = {
                "type": "string", "enum": list(pv.GENERAL),
                "description": "Omit for server default. auto rotates paid providers before SearXNG; balanced includes SearXNG in rotation; free_first tries SearXNG first; searxng never uses paid providers; exa/tavily set a preference, not a restriction.",
            }
        renders = tool.name in {"web_fetch_js", "web_extract", "web_research", "extract_authorized_article"}
        tool.annotations = ToolAnnotations(
            readOnlyHint=not renders, destructiveHint=False,
            idempotentHint=not renders and tool.name != "property_search",
            openWorldHint=tool.name != "get_current_datetime",
        )
    return tools


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    try:
        if name == "get_current_datetime":
            return _json_content(_clock())
        if name in {"property_search", "web_search", "web_research"}:
            try:
                request = server.request_context.request
            except LookupError:
                request = None
            try:
                state = pv.resolve(request.headers if request is not None else {}, _defaults())
            except Exception:
                return _json_content({'error':'Provider settings unavailable or client headers rejected.'})
            token = pv.current.set(state)
            try:
                handler = {"property_search": _handle_property_search,
                           "web_search": _handle_search, "web_research": _handle_research}[name]
                return await handler(arguments)
            finally:
                pv.current.reset(token)
        if name == "web_extract":
            return await _handle_extract(arguments)
        if name == "web_fetch":
            return await _handle_fetch(arguments)
        if name == "web_fetch_js":
            return await _handle_fetch_js(arguments)
        if name == "extract_authorized_article":
            return await _handle_authorized_article(arguments)
        if name == "web_fetch_archive":
            return await _handle_archive(arguments)
        if name == "youtube_transcript":
            return await _handle_youtube(arguments)
        raise ValueError(f"Unknown tool: {name}")
    except Exception as exc:
        return _json_content({"error": f"{type(exc).__name__}: {exc}", "tool": name})


async def run_stdio() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def _health_payload() -> bytes:
    payload = {
        "status": "ok",
        "service": SERVER_NAME,
        "time": datetime.now(timezone.utc).isoformat(),
    }
    return json.dumps(payload).encode()


class McpApp:
    def __init__(self) -> None:
        self.transport: Any = None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            return
        method = scope["method"]
        path = scope.get("path", "")
        if path == '/admin' or path.startswith('/admin/'):
            await pv.admin(scope, receive, send, _defaults())
            return
        cors_headers = []
        if MCP_CORS_ORIGIN:
            cors_headers = [
                (b"access-control-allow-origin", MCP_CORS_ORIGIN.encode()),
                (b"access-control-allow-methods", b"GET, POST, DELETE, OPTIONS"),
                (b"access-control-allow-headers", b"authorization, content-type, mcp-protocol-version, mcp-session-id, x-api-key, x-exa-api-key, x-tavily-api-key"),
            ]
        if method == "OPTIONS":
            await send({"type": "http.response.start", "status": 204, "headers": cors_headers})
            await send({"type": "http.response.body"})
            return
        if method == "GET" and path.rstrip("/") == "/health":
            body = _health_payload()
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())] + cors_headers,
            })
            await send({"type": "http.response.body", "body": body})
            return
        if not MCP_API_KEY.strip():
            await send({"type": "http.response.start", "status": 503, "headers": []})
            await send({"type": "http.response.body", "body": b"HTTP authentication not configured"})
            return
        if MCP_API_KEY:
            headers = {key.decode().lower(): value.decode() for key, value in scope.get("headers", [])}
            supplied = headers.get("x-api-key", "")
            authorization = headers.get("authorization", "")
            if authorization.lower().startswith("bearer "):
                supplied = authorization[7:]
            if not secrets.compare_digest(supplied, MCP_API_KEY):
                body = b'{"error":"unauthorized"}'
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())] + cors_headers,
                })
                await send({"type": "http.response.body", "body": body})
                return

        async def wrapped_send(event: dict[str, Any]) -> None:
            if event["type"] == "http.response.start" and cors_headers:
                existing = dict(event.get("headers") or [])
                for key, value in cors_headers:
                    existing.setdefault(key, value)
                event["headers"] = list(existing.items())
            await send(event)

        await self.transport.handle_request(scope, receive, wrapped_send)

    async def _lifespan(self, receive: Any, send: Any) -> None:
        import anyio
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

        startup_event = await receive()
        if startup_event.get("type") != "lifespan.startup":
            await send({"type": "lifespan.startup.failed", "message": "Expected lifespan.startup"})
            return
        # Independent clients commonly reuse JSON-RPC id 1. Never share response streams.
        self.transport = StreamableHTTPSessionManager(app=server, json_response=True, stateless=True)
        async with self.transport.run():
            async with anyio.create_task_group() as task_group:
                async def preload_reranker() -> None:
                    await asyncio.to_thread(_get_reranker)

                if RERANKER_PRELOAD and RERANKER_ENABLED:
                    task_group.start_soon(preload_reranker)
                await send({"type": "lifespan.startup.complete"})
                shutdown_event = await receive()
                if shutdown_event.get("type") == "lifespan.shutdown":
                    task_group.cancel_scope.cancel()
        await send({"type": "lifespan.shutdown.complete"})


def create_app() -> McpApp:
    return McpApp()


def main() -> None:
    parser = argparse.ArgumentParser(description="Agent-oriented web search MCP V2")
    parser.add_argument("--http", action="store_true", help="Run Streamable HTTP instead of stdio")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8083)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if args.http:
        import uvicorn

        uvicorn.run("server:create_app", factory=True, host=args.host, port=args.port, workers=args.workers, log_level="info")
    else:
        asyncio.run(run_stdio())


if __name__ == "__main__":
    main()
