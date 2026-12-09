"""Adapters in front of the SDK's OAuth endpoints: body limit, client authentication, rate limit.

- `/token` and `/revoke` read at most `MAX_FORM_BYTES` of an urlencoded body.
- The client may authenticate with `client_secret_post` or `client_secret_basic`
  (RFC 6749 section 2.3.1), as the authorization server metadata advertises. Both
  are turned into the post form, with the secret replaced by its digest, so the
  database never holds or compares the raw secret.
- The rate limit keys `/token` and `/revoke` by the client id only when the
  request carries that client's right secret, so a flood that knows the client
  id (it is not a secret) but not the secret cannot exhaust the owner's refresh.
  Other routes are keyed by the client address (the real one behind the proxy
  when FORWARDED_ALLOW_IPS is set).
"""

from __future__ import annotations

import base64
import binascii
import json
import time
from collections import defaultdict, deque
from collections.abc import Callable
from urllib.parse import parse_qsl, unquote, urlencode

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .security import digest

CLIENT_AUTH_PATHS = ("/token", "/revoke")
LIMITED_PATHS = ("/authorize", "/token", "/revoke", "/oauth/github/callback", "/oauth/consent")
# Routes whose credential is a token in the URL (ADR 018): limited per prefix.
LIMITED_PREFIXES = ("/upload/", "/download/")
WINDOW_SECONDS = 60
MAX_REQUESTS = 60
MAX_FORM_BYTES = 16 * 1024
FORM_TYPE = "application/x-www-form-urlencoded"
UNAUTHENTICATED_BUCKET = "client:unauthenticated"
# Above this many buckets, idle ones are dropped so addresses that come and go do not pile up.
MAX_IDLE_BUCKETS = 1024


class _Refused(Exception):
    def __init__(self, status: int, error: str):
        self.status = status
        self.error = error


async def _respond(
    send: Send, status: int, error: str, extra: list[tuple[bytes, bytes]] | None = None
) -> None:
    body = json.dumps({"error": error}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"cache-control", b"no-store"),
                *(extra or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers") or []:
        if key.lower() == name:
            return value.decode("latin-1")
    return None


async def read_form_body(scope: Scope, receive: Receive) -> bytes:
    """The whole body, refused above MAX_FORM_BYTES (declared or streamed)."""
    declared = _header(scope, b"content-length")
    if declared is not None:
        try:
            too_big = int(declared) > MAX_FORM_BYTES
        except ValueError:
            raise _Refused(400, "invalid_request") from None
        if too_big:
            raise _Refused(413, "invalid_request")
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise _Refused(400, "invalid_request")
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_FORM_BYTES:
            raise _Refused(413, "invalid_request")
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


def _replay(body: bytes) -> Receive:
    sent = False

    async def receive() -> Message:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


def _basic_credentials(scope: Scope) -> tuple[str, str] | None:
    """(client_id, secret) from an `Authorization: Basic` header, or None. Malformed raises."""
    auth = _header(scope, b"authorization")
    if not auth or not auth.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(auth[6:].strip().encode("ascii"), validate=True).decode("utf-8")
        client_id, secret = decoded.split(":", 1)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise _Refused(401, "invalid_client") from None
    return unquote(client_id), unquote(secret)


def form_client_credentials(scope: Scope, body: bytes) -> tuple[str, str] | None:
    """(client_id, secret) from Basic or the post form, or None when missing or malformed."""
    try:
        basic = _basic_credentials(scope)
    except _Refused:
        return None
    if basic:
        return basic
    try:
        fields = dict(parse_qsl(body.decode("utf-8"), keep_blank_values=True))
    except UnicodeDecodeError:
        return None
    client_id, secret = fields.get("client_id"), fields.get("client_secret")
    return (client_id, secret) if client_id and secret else None


class ClientSecretDigestMiddleware:
    """Normalize client authentication on /token and /revoke, and hash the secret.

    The SDK compares `client_secret` in constant time against `get_client()`,
    which returns the stored digest. Basic credentials move into the form (the
    client is registered for `client_secret_post`), so both methods work.
    """

    def __init__(self, app: ASGIApp, pepper: str) -> None:
        self.app = app
        self.pepper = pepper

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope.get("path") not in CLIENT_AUTH_PATHS
            or scope.get("method") != "POST"
        ):
            await self.app(scope, receive, send)
            return
        try:
            content_type = (_header(scope, b"content-type") or "").split(";")[0].strip().lower()
            if content_type != FORM_TYPE:
                raise _Refused(400, "invalid_request")
            body = await read_form_body(scope, receive)
            items = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
            basic = _basic_credentials(scope)
            if basic:
                basic_id, basic_secret = basic
                form_ids = {v for k, v in items if k == "client_id"}
                if form_ids - {basic_id} or any(k == "client_secret" for k, _ in items):
                    raise _Refused(401, "invalid_client")  # one client, one method
                items = [(k, v) for k, v in items if k != "client_id"]
                items += [("client_id", basic_id), ("client_secret", basic_secret)]
        except UnicodeDecodeError:
            await _respond(send, 400, "invalid_request")
            return
        except _Refused as refused:
            await _respond(send, refused.status, refused.error)
            return
        items = [(k, digest(self.pepper, v) if k == "client_secret" else v) for k, v in items]
        new_body = urlencode(items).encode("ascii")
        headers = [
            (k, v)
            for k, v in scope["headers"]
            if k.lower() not in (b"authorization", b"content-length", b"content-type")
        ]
        headers += [
            (b"content-type", FORM_TYPE.encode()),
            (b"content-length", str(len(new_body)).encode()),
        ]
        await self.app({**scope, "headers": headers}, _replay(new_body), send)


class RateLimitMiddleware:
    """In-process sliding-window limit on the OAuth endpoints, the login pages and the links.

    `/token` and `/revoke` are keyed by the client id when `is_authentic_client`
    accepts its id and secret; every other request to them shares one bucket, so
    it cannot reach the registered client's. `/upload/` and `/download/` are
    keyed by the client address and the prefix; other routes by the client
    address and the path.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        is_authentic_client: Callable[[str, str], bool] | None = None,
        max_requests: int = MAX_REQUESTS,
        window_seconds: int = WINDOW_SECONDS,
    ) -> None:
        self.app = app
        self.is_authentic_client = is_authentic_client or (lambda _client_id, _secret: False)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def _allow(self, key: tuple[str, str]) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        bucket = self._hits[key]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            return False
        bucket.append(now)
        if len(self._hits) > MAX_IDLE_BUCKETS:
            for stale in [k for k, b in self._hits.items() if not b or b[-1] < cutoff]:
                del self._hits[stale]
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        bucket_name = path if path in LIMITED_PATHS else next(
            (prefix for prefix in LIMITED_PREFIXES if path.startswith(prefix)), None
        )
        if bucket_name is None:
            await self.app(scope, receive, send)
            return
        if path in CLIENT_AUTH_PATHS and scope.get("method") == "POST":
            try:
                body = await read_form_body(scope, receive)
            except _Refused as refused:
                await _respond(send, refused.status, refused.error)
                return
            credentials = form_client_credentials(scope, body)
            authentic = credentials is not None and self.is_authentic_client(*credentials)
            owner = f"client:{credentials[0]}" if authentic else UNAUTHENTICATED_BUCKET
            key = (owner, path)
            receive = _replay(body)
        else:
            key = ((scope.get("client") or ("unknown", 0))[0], bucket_name)
        if not self._allow(key):
            retry = [(b"retry-after", str(self.window_seconds).encode())]
            await _respond(send, 429, "temporarily_unavailable", retry)
            return
        await self.app(scope, receive, send)
