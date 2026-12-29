"""Signed write against a server in gateway mode, on fictional records (ADR 021). CI only.

Plays the gateway: signs each request with the key in BRAIN_GATEWAY_HMAC_KEY. It checks that
a request without an assertion, or signed with another key, answers 401 with the right code,
then adds one fictional record and finds it with `search`.

Progress goes to stderr, as statuses and fixed codes only. The id of the new record is the
only output on stdout, so the caller can check the commit without printing the id.

    uv run python scripts/ci_gateway_probe.py http://127.0.0.1:8002/mcp
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
import time

import httpx2
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

from personal_brain import gateway

START_TIMEOUT = 120  # seconds; the server loads the embedding model before it listens
PING = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
JSON_HEADERS = {"content-type": "application/json"}
# One made-up word, absent from examples/records. The CI step looks for it in the logs.
CANARY = "zebrafish"
ENTRY = {
    "domain": "health",
    "event_type": "encounter",
    "date": "2026-07-14",
    "title": f"Fictional {CANARY} visit",
    "body": f"Fictional {CANARY} body.",
    "source": "ci",
}


def assertion(key: bytes, content: bytes) -> str:
    """The gateway's header for this JSON-RPC body."""
    method, name = gateway.call_target(content)
    now = int(time.time())
    payload = {
        "v": gateway.VERSION,
        "iss": gateway.ISSUER,
        "aud": gateway.DEFAULT_AUDIENCE,
        "sub": "ci",
        "scopes": ["brain:health:read", "brain:health:write"],
        "iat": now,
        "exp": now + gateway.MAX_LIFETIME,
        "jti": secrets.token_urlsafe(16),
        "method": method,
    }
    if name is not None:
        payload["name"] = name
    return gateway.sign(key, json.dumps(payload, separators=(",", ":")).encode())


class GatewayAuth(httpx2.Auth):
    """Signs every request, as mcp-gateway does."""

    requires_request_body = True

    def __init__(self, key: bytes):
        self.key = key

    def auth_flow(self, request):
        request.headers[gateway.HEADER] = assertion(self.key, request.content)
        yield request


async def wait_until_up(http: httpx2.AsyncClient, url: str) -> httpx2.Response | None:
    """The first answer to an unsigned ping. /health answers 405 in this mode."""
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        try:
            return await http.post(url, content=PING, headers=JSON_HEADERS)
        except httpx2.HTTPError:
            await asyncio.sleep(1)
    return None


def refused_with(response: httpx2.Response, code: str) -> bool:
    try:
        return response.status_code == 401 and response.json() == {"error": code}
    except ValueError:
        return False


async def check_refusals(url: str) -> str | None:
    """Return what failed, or None."""
    async with httpx2.AsyncClient(timeout=5) as http:
        response = await wait_until_up(http, url)
        if response is None:
            return "the server did not answer"
        if not refused_with(response, "identity.missing"):
            return f"no assertion: expected 401 identity.missing, status {response.status_code}"
        print("ok: no assertion, 401 identity.missing", file=sys.stderr)

        wrong = {gateway.HEADER: assertion(secrets.token_bytes(32), PING)}
        response = await http.post(url, content=PING, headers={**JSON_HEADERS, **wrong})
        if not refused_with(response, "identity.bad_signature"):
            return f"another key: expected 401 identity.bad_signature, status {response.status_code}"
        print("ok: another key, 401 identity.bad_signature", file=sys.stderr)
    return None


async def check_write(url: str, key: bytes) -> tuple[str | None, str | None]:
    """Return (what failed, id of the new record). One of them is None."""
    async with (
        httpx2.AsyncClient(auth=GatewayAuth(key), timeout=30) as http,
        Client(
            streamable_http_client(url, http_client=http, terminate_on_close=False),
            mode="auto",
            cache=None,
        ) as client,
    ):
        added = await client.call_tool("add_entry", ENTRY)
        answer = json.loads(added.content[0].text)
        if added.is_error or "id" not in answer:
            return f"add_entry: {answer.get('error', 'no id in the answer')}", None
        print("ok: signed add_entry", file=sys.stderr)

        found = await client.call_tool("search", {"query": CANARY})
        results = [] if found.is_error else found.structured_content["result"]
        # First, not alone: hybrid search may add neighbours after the keyword match (ADR 024).
        if not results or results[0]["id"] != answer["id"]:
            return "search: the new record is not the first result", None
        print("ok: search finds the new record first", file=sys.stderr)
        return None, answer["id"]


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: ci_gateway_probe.py <url of /mcp>", file=sys.stderr)
        return 2
    url, key = sys.argv[1], gateway.keys_from_env()[0]
    record_id = None
    failure = asyncio.run(check_refusals(url))
    if failure is None:
        failure, record_id = asyncio.run(check_write(url, key))
    if failure is not None:
        print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print(record_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
