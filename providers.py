"""Private provider settings. No provider credential is returned to the browser."""

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import httpx
from cryptography.fernet import Fernet
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

NAMES = ("exa", "tavily")
GENERAL = ("auto", "balanced", "free_first", "searxng", "exa", "tavily")
current = ContextVar("provider_settings", default=None)
_salt = secrets.token_bytes(32)


def configured():
    return bool(os.getenv("ADMIN_TOKEN") and os.getenv("VAULT_KEY"))


@contextmanager
def store():
    db = sqlite3.connect(
        os.getenv("PROVIDER_DB", "/home/app/settings/providers.db"), timeout=2
    )
    try:
        with db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value BLOB NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS usage (name TEXT PRIMARY KEY, day TEXT, calls INTEGER)"
            )
            yield db
    finally:
        db.close()


def cipher():
    return Fernet(base64.urlsafe_b64encode(bytes.fromhex(os.environ["VAULT_KEY"])))


def validate(value):
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 512
        or not all(33 <= ord(c) <= 126 for c in value)
    ):
        raise ValueError("Invalid provider key")
    return value


def resolve(headers, defaults):
    result = dict(defaults, allow=True, limit=0)
    result.setdefault("general", "auto")
    sources = {k: "Environment" if defaults[k] else "Not configured" for k in NAMES}
    if configured():
        with store() as db:
            for name, blob in db.execute("SELECT name,value FROM settings"):
                item = json.loads(cipher().decrypt(blob))
                if item["name"] != name:
                    raise ValueError("Invalid record")
                if name == "settings":
                    result.update(item["value"])
                elif name in NAMES:
                    result[name] = item["value"]
                    sources[name] = "Saved"
    for name in NAMES:
        header = "x-" + name + "-api-key"
        if headers.get(header, "").strip():
            if not result["allow"]:
                raise ValueError("Client keys disabled")
            result[name] = validate(headers[header])
            sources[name] = "Client"
    result["sources"] = sources
    return result


def partition(settings):
    # A process-local HMAC scopes the in-memory cache without storing raw secrets.
    return hmac.digest(
        _salt, json.dumps(settings, sort_keys=True).encode(), hashlib.sha256
    ).hex()


def reserve(name):
    if not configured():
        return
    with store() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT calls FROM usage WHERE name=? AND day=date('now')", (name,)
        ).fetchone()
        count = row[0] if row else 0
        limit = (current.get() or {}).get("limit", 0)
        if limit and count >= limit:
            raise RuntimeError("Daily request limit reached")
        db.execute(
            "INSERT OR REPLACE INTO usage VALUES (?,date('now'),?)", (name, count + 1)
        )


def status(defaults):
    state = resolve({}, defaults)
    with store() as db:
        calls = dict(db.execute("SELECT name,calls FROM usage WHERE day=date('now')"))
    return dict(
        state["sources"],
        calls=calls,
        **{k: state[k] for k in ("allow", "limit", "default", "general")},
    )


async def check(name, key):
    exa = name == "exa"
    url = "https://api.exa.ai/search" if exa else "https://api.tavily.com/search"
    headers = {"x-api-key": key} if exa else {"Authorization": "Bearer " + key}
    data = {"query": "example.org", ("numResults" if exa else "max_results"): 1}
    async with httpx.AsyncClient(
        trust_env=False, timeout=12, follow_redirects=False
    ) as client:
        response = await client.post(url, headers=headers, json=data)
        return response.status_code == 200 and isinstance(
            response.json().get("results"), list
        )


async def update(req, defaults):
    raw = bytearray()
    async for part in req.stream():
        if len(raw) + len(part) > 4096:
            raise ValueError()
        raw.extend(part)
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise TypeError()
    # Verify decryption before replacing any stored value.
    previous = resolve({}, defaults)
    action, name = data.get("action"), data.get("provider")
    if action == "settings":
        name = "settings"
        value = {
            "allow": data.get("allow"),
            "default": data.get("default"),
            "general": data.get("general", previous["general"]),
            "limit": data.get("limit", 0),
        }
        if (
            not isinstance(value["allow"], bool)
            or value["general"] not in GENERAL
            or value["default"] not in ("auto", "exa", "tavily", "searxng")
            or type(value["limit"]) is not int
            or not 0 <= value["limit"] <= 1000000
        ):
            raise ValueError()
    elif name not in NAMES or action not in ("test", "save", "clear"):
        raise ValueError()
    elif action == "test":
        state = resolve({}, defaults)
        key = validate(data.get("key") or state[name])
        token = current.set(state)
        try:
            reserve(name)
            ok = await check(name, key)
        finally:
            current.reset(token)
        return dict(status(defaults), verified=ok)
    elif action == "save":
        value = validate(data.get("key"))
    with store() as db:
        if action == "clear":
            db.execute("DELETE FROM settings WHERE name=?", (name,))
        else:
            encrypted = cipher().encrypt(
                json.dumps({"name": name, "value": value}).encode()
            )
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES (?,?)", (name, encrypted)
            )
    return status(defaults)


async def admin(scope, receive, send, defaults):
    req = Request(scope, receive)
    path = scope["path"].rstrip("/")
    common = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
    }
    expected = os.getenv("ADMIN_TOKEN", "")
    if not configured() or len(expected) < 32 or expected == os.getenv("MCP_API_KEY"):
        response = JSONResponse(
            {"error": "Admin disabled. Initialize independent admin credentials."}, 503
        )
    elif path == "/admin" and req.method == "GET":
        nonce = secrets.token_hex(16)
        common["Content-Security-Policy"] = (
            "default-src 'none'; connect-src 'self'; frame-ancestors 'none'; "
            f"base-uri 'none'; form-action 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'"
        )
        response = HTMLResponse(
            Path(__file__)
            .with_name("admin.html")
            .read_text()
            .replace("NONCE_VALUE", nonce)
        )
    elif path != "/admin/api" or req.method not in ("GET", "POST"):
        response = JSONResponse({}, 404)
    elif not secrets.compare_digest(
        req.headers.get("authorization", "").encode(), ("Bearer " + expected).encode()
    ):
        response = JSONResponse({"error": "Check the admin token."}, 401)
    else:
        try:
            result = (
                status(defaults) if req.method == "GET" else await update(req, defaults)
            )
            response = JSONResponse(result)
        except (ValueError, TypeError):
            response = JSONResponse({"error": "Check the key or setting."}, 400)
        except RuntimeError:
            response = JSONResponse({"error": "Daily request limit reached."}, 429)
        except Exception:  # noqa: BLE001 - never return remote response bodies or database details
            response = JSONResponse(
                {"error": "Provider or encrypted storage unavailable."}, 503
            )
    response.headers.update(common)
    await response(scope, receive, send)
