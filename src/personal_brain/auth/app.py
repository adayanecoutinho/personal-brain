"""Assemble the MCP server and the public ASGI app when --auth is on."""

from __future__ import annotations

import hmac
from collections.abc import Iterable
from pathlib import Path

from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.mcpserver import MCPServer
from pydantic import AnyHttpUrl
from starlette.types import ASGIApp

from personal_brain.attachment_routes import register_attachment_routes
from personal_brain.refresh import IndexRefresher
from personal_brain.server import create_server
from personal_brain.uploads import UploadStore
from personal_brain.writes import Writer

from .config import AuthConfig
from .github import GitHubIdentity, HttpxGitHubIdentity
from .middleware import ClientSecretDigestMiddleware, RateLimitMiddleware
from .provider import BrainOAuthProvider
from .routes import register_auth_pages
from .scopes import ALL_SCOPES
from .security import digest
from .store import AuthStore


def build_auth_settings(config: AuthConfig) -> AuthSettings:
    return AuthSettings(
        issuer_url=AnyHttpUrl(config.issuer_url),
        resource_server_url=AnyHttpUrl(config.resource_server_url),
        validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(
            enabled=False,
            valid_scopes=list(ALL_SCOPES),
        ),
        revocation_options=RevocationOptions(enabled=True),
        identity_assertion_enabled=False,
    )


def build_provider(
    config: AuthConfig, github: GitHubIdentity | None = None
) -> BrainOAuthProvider:
    store = AuthStore(config.auth_db)
    identity = github or HttpxGitHubIdentity(config.github_client_id, config.github_client_secret)
    return BrainOAuthProvider(config, store, identity)


def build_authenticated_server(
    db_path: Path,
    config: AuthConfig,
    allowed_domains: Iterable[str] | None = None,
    github: GitHubIdentity | None = None,
    *,
    refresher: IndexRefresher | None = None,
    writer: Writer | None = None,
    uploads: UploadStore | None = None,
    semantic=None,
) -> tuple[MCPServer, BrainOAuthProvider]:
    provider = build_provider(config, github)
    server = create_server(
        db_path,
        allowed_domains,
        auth_settings=build_auth_settings(config),
        auth_provider=provider,
        refresher=refresher,
        writer=writer,
        uploads=uploads if writer is not None else None,
        public_url=config.public_url,
        semantic=semantic,
    )
    register_auth_pages(server, provider)
    if writer is not None and uploads is not None:
        register_attachment_routes(server, uploads, writer.root)
    return server, provider


def wrap_app(app: ASGIApp, pepper: str, store: AuthStore | None = None) -> ASGIApp:
    """Digest of the client secret inside, rate limit outside (it sees the raw secret).

    With `store`, `/token` and `/revoke` requests that carry a registered client's
    right secret get that client's own bucket. Without it, they all share the
    unauthenticated bucket.
    """
    app = ClientSecretDigestMiddleware(app, pepper)
    if store is None:
        return RateLimitMiddleware(app)

    def is_authentic_client(client_id: str, secret: str) -> bool:
        row = store.get_client(client_id)
        return row is not None and hmac.compare_digest(row.secret_digest, digest(pepper, secret))

    return RateLimitMiddleware(app, is_authentic_client=is_authentic_client)
