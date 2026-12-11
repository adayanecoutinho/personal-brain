"""Gateway backend mode: the gateway's signed identity on internal HTTP (ADR 021).

Standard library only. The format is the gateway's (mcp-gateway ADR 005): the header
`X-Gateway-Assertion` carries `base64url(payload).base64url(HMAC-SHA256(key, payload))`,
without padding. The signature covers the exact decoded payload bytes, never a
re-serialized JSON, so any key order is accepted.

Check order: signature before the JSON is parsed, then `v` and `iss`, `aud`,
lifetime, method and name against the request, `jti` (replay) and, last, the scope.
Each failure is a fixed code. The assertion, the body and the arguments never reach
a log line or a response.

The verified scopes and `sub` reach the tools through a contextvar, so per-domain
and write gating work from the assertion as they work from an OAuth token.

With `--uploads` (ADR 022), a path dispatcher sits in front of the identity check. Only
paths under `/upload/` and `/download/` go to a separate app that holds the file routes
and nothing else; their one-time token is the credential (ADR 018). Every other path,
`/mcp` included, goes through the identity check.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import threading
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass

from .auth.scopes import domains_from_scopes

HEADER = "x-gateway-assertion"
VERSION = 1
ISSUER = "mcp-gateway"
DEFAULT_AUDIENCE = "brain"
MAX_LIFETIME = 60  # seconds between iat and exp
CLOCK_SKEW = 30  # seconds of clock tolerance
MIN_KEY_BYTES = 32
MAX_BODY_BYTES = 4 * 1024 * 1024  # the SDK's default limit

KEY_VAR = "BRAIN_GATEWAY_HMAC_KEY"
PREVIOUS_KEY_VAR = "BRAIN_GATEWAY_HMAC_KEY_PREVIOUS"
AUDIENCE_VAR = "BRAIN_MCP_AUDIENCE"
ALLOWED_HOSTS_VAR = "BRAIN_MCP_ALLOWED_HOSTS"
UPLOADS_PEPPER_VAR = "BRAIN_UPLOADS_PEPPER"
MIN_PEPPER_CHARS = 32
# The only paths that skip the identity check, and only with --uploads (ADR 022).
FILE_PREFIXES = ("/upload/", "/download/")

# code -> HTTP status, in the check order of the gateway's ADR 005.
CODES = {
    "identity.missing": 401,
    "identity.bad_signature": 401,
    "identity.wrong_audience": 401,
    "identity.expired": 401,
    "identity.wrong_call": 401,
    "identity.replayed": 401,
    "identity.insufficient_scope": 403,
}
# JSON-RPC methods whose request names a target, and the params field that names it.
NAMED_METHODS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}


@dataclass(frozen=True)
class GatewayIdentity:
    """What the tools may use from a verified assertion."""

    subject: str
    scopes: tuple[str, ...]


_identity: ContextVar[GatewayIdentity | None] = ContextVar("brain_gateway_identity", default=None)


def current_identity() -> GatewayIdentity | None:
    """The verified caller of this request, or None outside a verified request."""
    return _identity.get()


class IdentityError(Exception):
    """Identity failure with a fixed code; the message is only the code."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
        self.status = CODES[code]


class InvalidRequestError(ValueError):
    """The body is not one single JSON-RPC request (400, before the identity check)."""


class KeyConfigError(ValueError):
    """Missing or invalid HMAC key. The message never carries the value."""


def _b64decode(text: str | bytes) -> bytes:
    if isinstance(text, str):
        text = text.encode("ascii")
    return base64.urlsafe_b64decode(text + b"=" * (-len(text) % 4))


def b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decode_key(value: str | None, var: str) -> bytes:
    """A base64url key (padding optional) that decodes to at least 32 bytes."""
    value = (value or "").strip()
    if not value:
        raise KeyConfigError(f"{var} is not set")
    try:
        key = _b64decode(value)
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise KeyConfigError(f"{var} is not valid base64url") from None
    if len(key) < MIN_KEY_BYTES:
        raise KeyConfigError(f"{var} must decode to at least {MIN_KEY_BYTES} bytes")
    return key


def keys_from_env(environ: Mapping[str, str] | None = None) -> list[bytes]:
    """The current key and, during a rotation, the previous one."""
    environ = os.environ if environ is None else environ
    keys = [decode_key(environ.get(KEY_VAR), KEY_VAR)]
    if (environ.get(PREVIOUS_KEY_VAR) or "").strip():
        keys.append(decode_key(environ.get(PREVIOUS_KEY_VAR), PREVIOUS_KEY_VAR))
    return keys


def sign(key: bytes, payload_bytes: bytes) -> str:
    """The header for these payload bytes. Used by the tests and the ADR test vector."""
    signature = hmac.new(key, payload_bytes, hashlib.sha256).digest()
    return f"{b64encode(payload_bytes)}.{b64encode(signature)}"


class Verifier:
    """Checks assertions. Keeps the seen `jti` values until they expire (one process, one worker)."""

    def __init__(self, keys, audience: str = DEFAULT_AUDIENCE, clock=time.time):
        if not keys:
            raise KeyConfigError("at least one key is required")
        self.keys = list(keys)
        self.audience = audience
        self.clock = clock
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    def verify(self, header: str | None, method: str, name: str | None) -> dict:
        """Return the payload or raise IdentityError. `name` is None when the method names no target."""
        if not header:
            raise IdentityError("identity.missing")
        payload_bytes = self._check_signature(header)
        try:
            payload = json.loads(payload_bytes)
        except (ValueError, UnicodeDecodeError):
            raise IdentityError("identity.bad_signature") from None
        if (
            not isinstance(payload, dict)
            or payload.get("v") != VERSION
            or payload.get("iss") != ISSUER
        ):
            raise IdentityError("identity.bad_signature")
        if payload.get("aud") != self.audience:
            raise IdentityError("identity.wrong_audience")
        self._check_validity(payload)
        if payload.get("method") != method or payload.get("name") != name:
            raise IdentityError("identity.wrong_call")
        self._check_replay(payload)
        scopes = payload.get("scopes")
        # Any `brain:<domain>:read` of a known domain; a write scope alone is not enough.
        if not isinstance(scopes, list) or not domains_from_scopes(
            s for s in scopes if isinstance(s, str)
        ):
            raise IdentityError("identity.insufficient_scope")
        return payload

    def _check_signature(self, header: str) -> bytes:
        try:
            encoded_payload, encoded_signature = header.split(".")
            payload_bytes = _b64decode(encoded_payload)
            signature = _b64decode(encoded_signature)
        except (ValueError, binascii.Error, UnicodeEncodeError):
            raise IdentityError("identity.bad_signature") from None
        matched = False
        for key in self.keys:
            expected = hmac.new(key, payload_bytes, hashlib.sha256).digest()
            # Check every key, so the timing does not tell which one matched.
            matched = hmac.compare_digest(expected, signature) or matched
        if not matched:
            raise IdentityError("identity.bad_signature")
        return payload_bytes

    def _check_validity(self, payload: dict) -> None:
        iat, exp = payload.get("iat"), payload.get("exp")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (iat, exp)):
            raise IdentityError("identity.expired")
        now = self.clock()
        if (
            exp <= iat
            or exp - iat > MAX_LIFETIME
            or now > exp + CLOCK_SKEW
            or iat > now + CLOCK_SKEW
        ):
            raise IdentityError("identity.expired")

    def _check_replay(self, payload: dict) -> None:
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti:
            raise IdentityError("identity.replayed")
        now = self.clock()
        with self._lock:
            for seen, until in list(self._seen.items()):
                if until < now:
                    del self._seen[seen]
            if jti in self._seen:
                raise IdentityError("identity.replayed")
            self._seen[jti] = payload["exp"] + CLOCK_SKEW


def call_target(body: bytes) -> tuple[str, str | None]:
    """(method, name) of the JSON-RPC body. ValueError when it is not one single request."""
    message = json.loads(body)
    if not isinstance(message, dict) or not isinstance(message.get("method"), str):
        raise InvalidRequestError("not a single JSON-RPC message")
    method = message["method"]
    field = NAMED_METHODS.get(method)
    if field is None:
        return method, None
    params = message.get("params")
    name = params.get(field) if isinstance(params, dict) else None
    if not isinstance(name, str):
        raise InvalidRequestError("named method without a name")
    return method, name


_B64_SENTINEL = re.compile(r"^=\?base64\?(?P<payload>.*)\?=$")


def decode_header_value(value: str) -> str | None:
    """`Mcp-Name` as the SDK encodes it: literal, or `=?base64?...?=` in UTF-8.

    A malformed sentinel becomes None, so it never matches a name by chance.
    """
    match = _B64_SENTINEL.fullmatch(value)
    if match is None:
        return value
    payload = match.group("payload")
    try:
        decoded = base64.b64decode(payload, validate=True)
        if base64.b64encode(decoded).decode("ascii") != payload:
            return None
        return decoded.decode("utf-8")
    except (binascii.Error, ValueError):
        return None


async def _send_json(send, status: int, body: dict) -> None:
    data = json.dumps(body).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(data)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": data})


class IdentityMiddleware:
    """ASGI: POST only, bounded body, one JSON-RPC message, and a valid assertion bound to it."""

    def __init__(self, app, verifier: Verifier, max_body: int = MAX_BODY_BYTES):
        self.app = app
        self.verifier = verifier
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":  # lifespan passes through
            await self.app(scope, receive, send)
            return
        if scope["method"] != "POST":
            await _send_json(send, 405, {"error": "method_not_allowed"})
            return
        headers: dict[str, str] = {}
        for raw_name, raw_value in scope.get("headers", []):
            headers.setdefault(raw_name.decode("latin-1").lower(), raw_value.decode("latin-1"))
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > self.max_body:
            await _send_json(send, 413, {"error": "body_too_large"})
            return
        body = await self._read_body(receive)
        if body is None:
            await _send_json(send, 413, {"error": "body_too_large"})
            return
        try:
            method, name = call_target(body)
        except (ValueError, UnicodeDecodeError):
            await _send_json(send, 400, {"error": "invalid_request"})
            return
        try:
            # With the 2026-07-28 headers, they must match too.
            if "mcp-method" in headers and headers["mcp-method"] != method:
                raise IdentityError("identity.wrong_call")
            if "mcp-name" in headers and decode_header_value(headers["mcp-name"]) != name:
                raise IdentityError("identity.wrong_call")
            payload = self.verifier.verify(headers.get(HEADER), method, name)
        except IdentityError as error:
            await _send_json(send, error.status, {"error": error.code})
            return

        sub = payload.get("sub")
        identity = GatewayIdentity(
            subject=sub if isinstance(sub, str) else "",
            scopes=tuple(s for s in payload["scopes"] if isinstance(s, str)),
        )
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        token = _identity.set(identity)
        try:
            await self.app(scope, replay, send)
        finally:
            _identity.reset(token)

    async def _read_body(self, receive) -> bytes | None:
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return b"".join(chunks)
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_body:
                return None
            chunks.append(chunk)
            if not message.get("more_body", False):
                return b"".join(chunks)


def http_settings(port: int, environ: Mapping[str, str] | None = None) -> tuple[list[str], str]:
    """Allowed hosts and audience. Raises ValueError on an empty host list."""
    environ = os.environ if environ is None else environ
    raw_hosts = environ.get(ALLOWED_HOSTS_VAR)
    if raw_hosts is None:
        allowed = [f"127.0.0.1:{port}", f"localhost:{port}"]
    else:
        allowed = [item.strip() for item in raw_hosts.split(",") if item.strip()]
    if not allowed:
        raise ValueError(f"{ALLOWED_HOSTS_VAR} is empty: every request would be refused")
    audience = (environ.get(AUDIENCE_VAR) or DEFAULT_AUDIENCE).strip()
    return allowed, audience


def uploads_pepper_from_env(environ: Mapping[str, str] | None = None) -> str:
    """The key of the upload and download token digests. The message never carries the value."""
    environ = os.environ if environ is None else environ
    value = (environ.get(UPLOADS_PEPPER_VAR) or "").strip()
    if not value:
        raise KeyConfigError(f"{UPLOADS_PEPPER_VAR} is not set")
    if len(value) < MIN_PEPPER_CHARS:
        raise KeyConfigError(f"{UPLOADS_PEPPER_VAR} must have at least {MIN_PEPPER_CHARS} characters")
    return value


class _RouteCollector:
    """Takes `custom_route` registrations, so the file routes live in their own app."""

    def __init__(self) -> None:
        self.routes: list = []

    def custom_route(self, path, methods, name=None, include_in_schema=True):
        from starlette.routing import Route

        def decorator(endpoint):
            self.routes.append(
                Route(path, endpoint, methods=methods, name=name, include_in_schema=include_in_schema)
            )
            return endpoint

        return decorator


def build_files_app(store, records_dir):
    """The upload page, its POST, the done page and the download route, nothing else.

    Rate-limited per prefix, as on the public service (ADR 018). No MCP route lives here.
    """
    from starlette.applications import Starlette

    from .attachment_routes import register_attachment_routes
    from .auth.middleware import RateLimitMiddleware

    collector = _RouteCollector()
    register_attachment_routes(collector, store, records_dir)
    return RateLimitMiddleware(Starlette(routes=collector.routes))


class PathDispatcher:
    """File paths to the files app; everything else, lifespan included, to the identity check."""

    def __init__(self, files_app, mcp_app):
        self.files_app = files_app
        self.mcp_app = mcp_app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and str(scope.get("path", "")).startswith(FILE_PREFIXES):
            await self.files_app(scope, receive, send)
            return
        await self.mcp_app(scope, receive, send)


def build_gateway_app(
    server, keys, allowed_hosts, audience: str = DEFAULT_AUDIENCE, clock=None, files_app=None
):
    """ASGI app: stateless Streamable HTTP with JSON responses, behind the gateway assertion.

    With `files_app` (ADR 022), the file paths go there and never reach the MCP app.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=list(allowed_hosts),
        allowed_origins=[],
    )
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, transport_security=security
    )
    verifier = Verifier(keys, audience=audience, **({"clock": clock} if clock else {}))
    identity = IdentityMiddleware(app, verifier)
    if files_app is None:
        return identity
    return PathDispatcher(files_app, identity)
