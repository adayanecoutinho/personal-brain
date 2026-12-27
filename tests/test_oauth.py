"""OAuth gate from ADR 015, section 7 / pedido 025. No network: GitHub is faked."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import io
import logging
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import pytest
import yaml
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient

from personal_brain.auth.app import build_authenticated_server, wrap_app
from personal_brain.auth.config import load_auth_config, missing_auth_settings
from personal_brain.auth.github import FakeGitHubIdentity
from personal_brain.auth.logging import LOGIN_DENIED, LOGIN_OK, configure_auth_logging
from personal_brain.auth.pages import safe_form_action_origin
from personal_brain.auth.scopes import DOMAIN_SCOPES
from personal_brain.auth.security import digest, new_token
from personal_brain.auth.store import REUSE_GRACE_SECONDS, AuthStore, TokenRow
from personal_brain.cli import main
from personal_brain.logcheck import find_leaks, make_canaries
from personal_brain.server import create_server

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "records"
PUBLIC_URL = "https://brain.example.invalid"
RESOURCE = f"{PUBLIC_URL}/mcp"
ALLOWED_ID = 10000001
PEPPER = "test-pepper-value-not-used-in-production-xx"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


def _env() -> dict[str, str]:
    return {
        "GITHUB_CLIENT_ID": "ov_example_client_id",
        "GITHUB_CLIENT_SECRET": "example-github-secret",
        "ALLOWED_GITHUB_USER_ID": str(ALLOWED_ID),
        "TOKEN_PEPPER": PEPPER,
    }


def _pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _config(tmp_path: Path):
    return load_auth_config(public_url=PUBLIC_URL, auth_db=tmp_path / "auth.db", env=_env())


def _client_app(tmp_path: Path, db: Path, github: FakeGitHubIdentity | None = None, domains=None):
    config = _config(tmp_path)
    identity = github or FakeGitHubIdentity(ALLOWED_ID)
    server, provider = build_authenticated_server(db, config, domains, github=identity)
    app = wrap_app(server.streamable_http_app(), config.token_pepper, provider.store)
    return TestClient(app, base_url=PUBLIC_URL), provider, identity, config


def _register_client(provider, redirect: str = REDIRECT, scopes=None) -> tuple[str, str]:
    scopes = list(scopes or DOMAIN_SCOPES.values())
    client_id = new_token()
    secret = new_token()
    provider.store.add_client(client_id, digest(PEPPER, secret), [redirect], scopes)
    return client_id, secret


def _authorize(
    http: TestClient,
    client_id: str,
    challenge: str,
    scopes: str,
    state: str = "client-state",
    redirect_uri: str = REDIRECT,
) -> str:
    response = http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
            "scope": scopes,
            "state": state,
        },
        follow_redirects=False,
    )
    assert response.status_code in (302, 303)
    location = response.headers["location"]
    return parse_qs(urlparse(location).query)["state"][0]



def _form_post(http: TestClient, path: str, data, **kwargs):
    """httpx 0.29 no longer sends TestClient(data=) as a form body."""
    if hasattr(data, "items"):
        items = list(data.items())
    else:
        items = list(data)
    headers = dict(kwargs.pop("headers", {}) or {})
    headers["Content-Type"] = "application/x-www-form-urlencoded"
    return http.post(path, content=urlencode(items).encode("ascii"), headers=headers, **kwargs)


def _consent(http: TestClient, provider, github_state: str, github_code: str = "gh-code-1", grant=None) -> str:
    callback = http.get(
        "/oauth/github/callback",
        params={"state": github_state, "code": github_code},
        follow_redirects=False,
    )
    assert callback.status_code == 200
    pending = provider.store.get_pending_by_state(github_state)
    assert pending is not None and pending.consent_csrf
    grant = grant if grant is not None else pending.scopes
    # starlette TestClient accepts a list for the same key via a list of tuples
    form = [("csrf", pending.consent_csrf)] + [("scope", s) for s in grant]
    granted = _form_post(http, f"/oauth/consent?request={pending.id}", form, follow_redirects=False)
    assert granted.status_code in (302, 303)
    location = granted.headers["location"]
    assert location.startswith(REDIRECT)
    params = parse_qs(urlparse(location).query)
    assert params.get("state") == ["client-state"]
    return params["code"][0]


def _token(http: TestClient, client_id: str, secret: str, code: str, verifier: str) -> dict:
    response = _form_post(
        http,
        "/token",
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "client_secret": secret,
            "code_verifier": verifier,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _full_login(http, provider, scopes: str | None = None) -> dict:
    client_id, secret = _register_client(provider)
    verifier, challenge = _pkce()
    scope = scopes or " ".join(DOMAIN_SCOPES.values())
    github_state = _authorize(http, client_id, challenge, scope)
    code = _consent(http, provider, github_state)
    tokens = _token(http, client_id, secret, code, verifier)
    tokens["client_id"] = client_id
    tokens["client_secret"] = secret
    return tokens


def test_request_without_token_returns_401_with_resource_metadata(tmp_path, db):
    http, _, _, _ = _client_app(tmp_path, db)
    response = http.post("/mcp", headers={"Content-Type": "application/json"}, json={})
    assert response.status_code == 401
    www = response.headers.get("www-authenticate", "")
    assert "resource_metadata=" in www
    assert "oauth-protected-resource" in www


def test_wrong_github_account_is_denied_even_if_login_could_match(tmp_path, db):
    github = FakeGitHubIdentity(user_id=99999999)
    http, provider, _, _ = _client_app(tmp_path, db, github=github)
    client_id, _secret = _register_client(provider)
    _verifier, challenge = _pkce()
    github_state = _authorize(http, client_id, challenge, "brain:training:read")
    denied = http.get(
        "/oauth/github/callback",
        params={"state": github_state, "code": "gh-other"},
    )
    assert denied.status_code == 403
    assert "Acesso negado" in denied.text
    assert "99999999" not in denied.text
    assert "gho_fake" not in denied.text


def test_wrong_expired_or_reused_state_is_refused(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    client_id, _secret = _register_client(provider)
    _verifier, challenge = _pkce()
    github_state = _authorize(http, client_id, challenge, "brain:training:read")

    wrong = http.get("/oauth/github/callback", params={"state": "not-the-state", "code": "x"})
    assert wrong.status_code == 403
    assert "Acesso negado" in wrong.text

    pending = provider.store.get_pending_by_state(github_state)
    assert pending is not None
    # Expire the pending request.
    with closing(__import__("sqlite3").connect(provider.store.path)) as conn:
        conn.execute("UPDATE pending_requests SET created_at = 0 WHERE github_state = ?", (github_state,))
        conn.commit()
    expired = http.get("/oauth/github/callback", params={"state": github_state, "code": "x"})
    assert expired.status_code == 403

    # Fresh request, reuse the state.
    http2, provider2, _, _ = _client_app(tmp_path, db)
    # same auth.db, new app wrapping the same db
    client_id2, _ = _register_client(provider2)
    _v, ch = _pkce()
    state2 = _authorize(http2, client_id2, ch, "brain:training:read")
    first = http2.get("/oauth/github/callback", params={"state": state2, "code": "ok"})
    assert first.status_code == 200
    reused = http2.get("/oauth/github/callback", params={"state": state2, "code": "ok"})
    assert reused.status_code == 403


def test_token_for_another_resource_is_refused(tmp_path, db):
    http, provider, _, config = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    # Rewrite the stored resource of this access token.
    token_digest = digest(PEPPER, tokens["access_token"])
    with closing(sqlite3.connect(config.auth_db)) as conn:
        conn.execute(
            "UPDATE access_tokens SET resource = ? WHERE token_digest = ?",
            ("https://other.example.invalid/mcp", token_digest),
        )
        conn.commit()
    response = http.post(
        "/mcp",
        headers={"Authorization": f"Bearer {tokens['access_token']}", "Content-Type": "application/json"},
        json={},
    )
    assert response.status_code in (401, 403)


def test_expired_token_is_refused(tmp_path, db):
    http, provider, _, config = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    token_digest = digest(PEPPER, tokens["access_token"])
    with closing(sqlite3.connect(config.auth_db)) as conn:
        conn.execute(
            "UPDATE access_tokens SET expires_at = ? WHERE token_digest = ?",
            (int(time.time()) - 10, token_digest),
        )
        conn.commit()
    response = http.post(
        "/mcp",
        headers={"Authorization": f"Bearer {tokens['access_token']}", "Content-Type": "application/json"},
        json={},
    )
    assert response.status_code == 401


def _text_values(db_path: Path):
    with closing(sqlite3.connect(db_path)) as conn:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )]
        for table in tables:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            for row in rows:
                for value in row:
                    if isinstance(value, str):
                        yield value


def _assert_tokens_not_stored(db_path: Path, tokens: list[str]) -> None:
    stored = list(_text_values(db_path))
    for token in tokens:
        assert token
        assert all(token not in value for value in stored)


def _mcp_status(http: TestClient, access_token: str) -> int:
    return http.post(
        "/mcp",
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
        json={},
    ).status_code


def _refresh_body(tokens: dict, refresh_token: str) -> dict:
    return {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": tokens["client_id"],
        "client_secret": tokens["client_secret"],
    }


def test_refresh_does_not_store_tokens_in_plaintext(tmp_path, db):
    http, provider, _, config = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    first = _form_post(http, "/token", _refresh_body(tokens, tokens["refresh_token"]))
    assert first.status_code == 200, first.text
    pair = first.json()
    _assert_tokens_not_stored(
        config.auth_db,
        [
            tokens["access_token"],
            tokens["refresh_token"],
            pair["access_token"],
            pair["refresh_token"],
        ],
    )


def test_refresh_reuse_within_grace_issues_a_new_working_pair(tmp_path, db):
    http, provider, _, config = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    body = _refresh_body(tokens, tokens["refresh_token"])
    first = _form_post(http, "/token", body)
    assert first.status_code == 200, first.text
    pair = first.json()
    second = _form_post(http, "/token", body)
    assert second.status_code == 200, second.text
    other = second.json()
    assert other["access_token"] != pair["access_token"]
    assert other["refresh_token"] != pair["refresh_token"]
    assert asyncio.run(provider.load_access_token(pair["access_token"])) is not None
    assert asyncio.run(provider.load_access_token(other["access_token"])) is not None
    _assert_tokens_not_stored(
        config.auth_db,
        [pair["access_token"], pair["refresh_token"], other["access_token"], other["refresh_token"]],
    )


def test_refresh_reuse_after_grace_revokes_the_family(tmp_path, db):
    http, provider, _, config = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    body = _refresh_body(tokens, tokens["refresh_token"])
    first = _form_post(http, "/token", body)
    pair = first.json()
    second = _form_post(http, "/token", body)
    other = second.json()
    old_digest = digest(PEPPER, tokens["refresh_token"])
    with closing(sqlite3.connect(config.auth_db)) as conn:
        conn.execute(
            "UPDATE refresh_graces SET rotated_at = ? WHERE old_digest = ?",
            (int(time.time()) - (REUSE_GRACE_SECONDS + 5), old_digest),
        )
        conn.commit()
    third = _form_post(http, "/token", body)
    assert third.status_code == 400
    for refresh in (pair["refresh_token"], other["refresh_token"]):
        reused = _form_post(http, "/token", _refresh_body(tokens, refresh))
        assert reused.status_code == 400
    assert _mcp_status(http, pair["access_token"]) == 401
    assert _mcp_status(http, other["access_token"]) == 401


def test_expired_grace_rows_are_deleted_on_next_rotation(tmp_path, db):
    http, provider, _, config = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    first = _form_post(http, "/token", _refresh_body(tokens, tokens["refresh_token"]))
    assert first.status_code == 200, first.text
    pair = first.json()
    old_digest = digest(PEPPER, tokens["refresh_token"])
    with closing(sqlite3.connect(config.auth_db)) as conn:
        conn.execute(
            "UPDATE refresh_graces SET rotated_at = ? WHERE old_digest = ?",
            (int(time.time()) - (REUSE_GRACE_SECONDS + 5), old_digest),
        )
        conn.commit()
    later = _form_post(http, "/token", _refresh_body(tokens, pair["refresh_token"]))
    assert later.status_code == 200, later.text
    with closing(sqlite3.connect(config.auth_db)) as conn:
        leftover = conn.execute(
            "SELECT 1 FROM refresh_graces WHERE old_digest = ?", (old_digest,)
        ).fetchone()
        remaining = conn.execute("SELECT old_digest FROM refresh_graces").fetchall()
    assert leftover is None
    assert remaining  # the rotation that purged the old row still records its own grace


def test_auth_pages_send_security_headers(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    denied = http.get("/oauth/github/callback", params={"state": "missing", "code": "x"})
    assert denied.status_code == 403
    client_id, _secret = _register_client(provider)
    _verifier, challenge = _pkce()
    github_state = _authorize(http, client_id, challenge, "brain:training:read")
    consent = http.get(
        "/oauth/github/callback",
        params={"state": github_state, "code": "gh-code-1"},
        follow_redirects=False,
    )
    assert consent.status_code == 200
    assert client_id in consent.text
    assert "claude.ai" in consent.text
    expected = {
        "x-frame-options": "DENY",
        "cache-control": "no-store",
        "referrer-policy": "no-referrer",
    }
    for response in (denied, consent):
        for name, value in expected.items():
            assert response.headers.get(name) == value
        assert response.headers.get("x-content-type-options") == "nosniff"
    assert denied.headers.get("content-security-policy") == (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    )
    assert consent.headers.get("content-security-policy") == (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://claude.ai; "
        "frame-ancestors 'none'; base-uri 'none'"
    )


def _form_action(csp: str) -> list[str]:
    for directive in csp.split(";"):
        parts = directive.strip().split()
        if parts and parts[0] == "form-action":
            return parts[1:]
    raise AssertionError(f"no form-action in {csp!r}")


def test_consent_page_csp_allows_pending_redirect_origin(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    client_id, _secret = _register_client(provider)
    _verifier, challenge = _pkce()
    github_state = _authorize(http, client_id, challenge, "brain:training:read")
    consent = http.get(
        "/oauth/github/callback",
        params={"state": github_state, "code": "gh-code-1"},
        follow_redirects=False,
    )
    assert consent.status_code == 200
    csp = consent.headers["content-security-policy"]
    assert "form-action 'self' https://claude.ai" in csp
    assert _form_action(csp) == ["'self'", "https://claude.ai"]


def test_denied_page_csp_keeps_form_action_self(tmp_path, db):
    http, _, _, _ = _client_app(tmp_path, db)
    denied = http.get("/oauth/github/callback", params={"state": "missing", "code": "x"})
    assert denied.status_code == 403
    assert _form_action(denied.headers["content-security-policy"]) == ["'self'"]


def test_consent_csp_origin_strips_path_and_query(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    redirect = "https://claude.ai/api/mcp/auth_callback?foo=bar"
    client_id, _secret = _register_client(provider, redirect=redirect)
    _verifier, challenge = _pkce()
    github_state = _authorize(
        http, client_id, challenge, "brain:training:read", redirect_uri=redirect
    )
    consent = http.get(
        "/oauth/github/callback",
        params={"state": github_state, "code": "gh-code-1"},
        follow_redirects=False,
    )
    assert consent.status_code == 200
    csp = consent.headers["content-security-policy"]
    assert _form_action(csp) == ["'self'", "https://claude.ai"]
    assert "/api/mcp/auth_callback" not in csp
    assert "foo" not in csp
    assert "?" not in csp


def test_safe_form_action_origin():
    assert (
        safe_form_action_origin("https://claude.ai/api/mcp/auth_callback?foo=bar#x")
        == "https://claude.ai"
    )
    assert safe_form_action_origin("https://claude.ai:443/path") == "https://claude.ai"
    assert safe_form_action_origin("http://localhost:8787/cb") == "http://localhost:8787"
    assert safe_form_action_origin("http://example.com/cb") is None
    assert safe_form_action_origin("https://user:pass@claude.ai/cb") is None
    assert safe_form_action_origin("not-a-url") is None


def test_wrong_csrf_is_refused(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    client_id, _secret = _register_client(provider)
    _verifier, challenge = _pkce()
    github_state = _authorize(http, client_id, challenge, "brain:training:read")
    callback = http.get(
        "/oauth/github/callback",
        params={"state": github_state, "code": "gh-code-1"},
        follow_redirects=False,
    )
    assert callback.status_code == 200
    pending = provider.store.get_pending_by_state(github_state)
    assert pending is not None
    refused = _form_post(
        http,
        f"/oauth/consent?request={pending.id}",
        [("csrf", "this-is-not-the-csrf-token"), ("scope", "brain:training:read")],
        follow_redirects=False,
    )
    assert refused.status_code == 403
    assert "location" not in {k.lower() for k in refused.headers}
    still = provider.store.get_pending(pending.id)
    assert still is not None


def test_consent_without_domains_does_not_issue_a_code(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    client_id, _secret = _register_client(provider)
    _verifier, challenge = _pkce()
    github_state = _authorize(http, client_id, challenge, "brain:training:read")
    callback = http.get(
        "/oauth/github/callback",
        params={"state": github_state, "code": "gh-code-1"},
        follow_redirects=False,
    )
    assert callback.status_code == 200
    pending = provider.store.get_pending_by_state(github_state)
    assert pending is not None and pending.consent_csrf
    refused = _form_post(
        http,
        f"/oauth/consent?request={pending.id}",
        [("csrf", pending.consent_csrf)],
        follow_redirects=False,
    )
    assert refused.status_code == 403
    assert provider.store.get_pending(pending.id) is not None


def test_try_rotate_refresh_claims_a_token_once(tmp_path):
    store = AuthStore(tmp_path / "auth.db")
    token_digest = digest(PEPPER, "refresh-placeholder")
    family_id = "family-1"
    store.save_refresh_token(
        TokenRow(
            token_digest=token_digest,
            client_id="client",
            scopes=["brain:training:read"],
            expires_at=int(time.time()) + 60,
            resource=RESOURCE,
            subject=str(ALLOWED_ID),
            family_id=family_id,
            revoked=False,
        )
    )
    assert store.try_rotate_refresh(token_digest, family_id) is True
    assert store.try_rotate_refresh(token_digest, family_id) is False
    assert store.get_refresh_token(token_digest).revoked is True


def test_training_scope_does_not_see_health_records(tmp_path, db):
    # Scope narrowing uses the same filter as ADR 011; the token is injected
    # through the auth context the HTTP middleware would set.
    config = _config(tmp_path)
    github = FakeGitHubIdentity(ALLOWED_ID)
    server, _provider = build_authenticated_server(db, config, github=github)
    token = AccessToken(
        token="unused",
        client_id="client",
        scopes=["brain:training:read"],
        expires_at=int(time.time()) + 3600,
        resource=RESOURCE,
        subject=str(ALLOWED_ID),
    )
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        found = str(asyncio.run(server.call_tool("search", {"query": "fictional", "limit": 20})))
        assert "train-method-progressive-overload" in found
        health = str(asyncio.run(server.call_tool("read_entry", {"id": "exam-2026-04-02-blood"})))
        missing = str(asyncio.run(server.call_tool("read_entry", {"id": "does-not-exist"})))
        assert "not_found" in health
        assert health == missing
    finally:
        auth_context_var.reset(reset)


def test_redirect_uri_other_than_registered_is_refused(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    client_id, _secret = _register_client(provider)
    _verifier, challenge = _pkce()
    response = http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "https://attacker.example.invalid/callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
        },
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "https://attacker.example.invalid" not in (response.headers.get("location") or "")


def test_unknown_client_id_is_refused(tmp_path, db):
    http, _, _, _ = _client_app(tmp_path, db)
    _verifier, challenge = _pkce()
    response = http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": "does-not-exist",
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
        },
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_register_endpoint_does_not_exist(tmp_path, db):
    http, _, _, _ = _client_app(tmp_path, db)
    response = http.post("/register", json={"redirect_uris": [REDIRECT]})
    assert response.status_code == 404
    metadata = http.get("/.well-known/oauth-authorization-server")
    assert metadata.status_code == 200
    body = metadata.json()
    assert "registration_endpoint" not in body
    assert body.get("client_id_metadata_document_supported") in (None, False)


def test_auth_refuses_to_start_when_settings_are_missing(tmp_path, db):
    missing = missing_auth_settings(public_url=None, auth_db=None, env={})
    assert "GITHUB_CLIENT_ID" in missing
    assert "GITHUB_CLIENT_SECRET" in missing
    assert "ALLOWED_GITHUB_USER_ID" in missing
    assert "TOKEN_PEPPER" in missing
    assert "--public-url" in missing
    assert "--auth-db" in missing
    code = main(
        [
            "serve",
            "--transport",
            "http",
            "--db",
            str(db),
            "--auth",
        ]
    )
    assert code == 1


def test_check_deploy_script_catches_proxy_labels_on_private_service(tmp_path):
    _, module = _load_check_deploy()
    compose = _all_examples()
    good, bad = tmp_path / "good.yml", tmp_path / "bad.yml"
    good.write_text(yaml.safe_dump(compose), encoding="utf-8")
    assert module.main(["--stage", "public", str(good)]) == 0

    # Give the private service a Traefik label.
    compose["services"]["brain-private"]["labels"] = ["traefik.enable=true"]
    bad.write_text(yaml.safe_dump(compose), encoding="utf-8")
    assert module.main(["--stage", "public", str(bad)]) == 1


def _load_check_deploy():
    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("check_deploy", root / "scripts" / "check-deploy.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["check_deploy"] = module
    spec.loader.exec_module(module)
    return root, module


def _all_examples():
    """The three example files as one layout: every service, volume and network."""
    root = Path(__file__).resolve().parent.parent
    merged = {"services": {}, "volumes": {}, "networks": {}}
    for name in ("docker-compose.private.example.yml", "docker-compose.oauth.example.yml",
                 "docker-compose.example.yml"):
        compose = yaml.safe_load((root / name).read_text(encoding="utf-8"))
        for section, items in merged.items():
            items.update(compose.get(section) or {})
    return merged


def _compose_without_labels(tmp_path):
    compose = _all_examples()
    for service in compose["services"].values():
        service.pop("labels", None)  # brain-public's and brain-gateway's file route (ADR 022)
    gateway = compose["services"]["brain-gateway"]
    # Without its file route, brain-gateway is the read-only layout of ADR 021.
    for flag in ("--writable", "--uploads", "/data/uploads", "--public-url",
                 "https://files.example.invalid"):
        gateway["command"].remove(flag)
    gateway["volumes"] = ["records:/data/records:ro", "index-gateway:/data/index"]
    path = tmp_path / "no-labels.yml"
    path.write_text(yaml.safe_dump(compose), encoding="utf-8")
    return path


def test_check_deploy_private_only_accepts_compose_without_labels(tmp_path):
    _, module = _load_check_deploy()
    path = _compose_without_labels(tmp_path)
    assert module.main(["--stage", "private-only", str(path)]) == 0
    # The same file fails the default stage, which refuses brain-public, and the public
    # stage: brain-public needs labels.
    assert module.main([str(path)]) == 1
    assert module.main(["--stage", "public", str(path)]) == 1


def test_check_deploy_private_only_rejects_labels(tmp_path):
    _, module = _load_check_deploy()
    example = tmp_path / "all.yml"
    example.write_text(yaml.safe_dump(_all_examples()), encoding="utf-8")
    assert module.main(["--stage", "private-only", str(example)]) == 1
    errors = module.check(_all_examples(), "private-only")
    assert any("brain-public" in e for e in errors)

    bad = tmp_path / "private-labels.yml"
    compose = yaml.safe_load(_compose_without_labels(tmp_path).read_text(encoding="utf-8"))
    compose["services"]["brain-private"]["labels"] = ["traefik.enable=true"]
    bad.write_text(yaml.safe_dump(compose), encoding="utf-8")
    assert module.main(["--stage", "private-only", str(bad)]) == 1


def test_check_deploy_gateway_stage_is_the_default_and_public_still_accepts_every_service(tmp_path):
    root, module = _load_check_deploy()
    example = root / "docker-compose.example.yml"
    assert module.main([str(example)]) == 0
    assert module.main(["--stage", "gateway", str(example)]) == 0
    every = tmp_path / "all.yml"
    every.write_text(yaml.safe_dump(_all_examples()), encoding="utf-8")
    assert module.main(["--stage", "public", str(every)]) == 0
    assert module.main([str(every)]) == 1  # brain-public is not in the default layout


def test_check_deploy_rejects_unknown_stage(tmp_path):
    root, module = _load_check_deploy()
    with pytest.raises(SystemExit):
        module.main(["--stage", "nope", str(root / "docker-compose.example.yml")])


def test_example_compose_requires_forwarded_allow_ips_without_a_default():
    _, module = _load_check_deploy()
    compose = _all_examples()
    for name in ("brain-public", "brain-gateway"):
        value = compose["services"][name]["environment"]["FORWARDED_ALLOW_IPS"]
        assert value.startswith("${PROXY_SUBNET:?")  # compose refuses to start without it
    assert module.warnings(compose, "public") == []


def test_check_deploy_warns_when_forwarded_allow_ips_is_missing(tmp_path, capsys):
    root, module = _load_check_deploy()
    text = (root / "docker-compose.oauth.example.yml").read_text(encoding="utf-8")
    lines = [line for line in text.splitlines(keepends=True) if "FORWARDED_ALLOW_IPS:" not in line]
    path = tmp_path / "no-forwarded.yml"
    path.write_text("".join(lines), encoding="utf-8")
    assert module.main(["--stage", "public", str(path)]) == 0  # a warning, not a failure
    assert "WARN: brain-public does not set FORWARDED_ALLOW_IPS" in capsys.readouterr().err
    listed = {"services": {"brain-public": {"environment": ["FORWARDED_ALLOW_IPS=192.0.2.0/24"]}}}
    assert module.warnings(listed, "public") == []
    assert module.warnings(listed, "private-only") == []


def test_dockerfile_prepares_auth_directory():
    root = Path(__file__).resolve().parent.parent
    text = (root / "Dockerfile").read_text(encoding="utf-8")
    assert "/data/auth" in text
    assert "chown brain /data/index /data/auth" in text
    assert "chmod 700 /data/auth" in text


def test_log_check_passes_after_full_auth_flow(tmp_path, db):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.INFO)
    logger = logging.getLogger("personal_brain.auth")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        http, provider, identity, _ = _client_app(tmp_path, db)
        canaries = make_canaries(prefix="authcanary")
        tokens = _full_login(http, provider)
        metadata = http.get("/.well-known/oauth-authorization-server")
        assert metadata.status_code == 200
        # Drive the same canary paths as send_auth_canaries, through the in-process
        # app. The fictional public hostname must not be resolved on the network.
        http.get("/oauth/github/callback", params={"state": canaries[0], "code": canaries[1]})
        _form_post(
            http,
            "/token",
            {
                "grant_type": "authorization_code",
                "code": canaries[1],
                "client_id": canaries[2],
                "code_verifier": "a" * 43,
                "redirect_uri": REDIRECT,
            },
        )
        logs = stream.getvalue()
        # Event names are allowed.
        assert LOGIN_OK.split()[0] in logs or LOGIN_OK in logs or "auth.login" in logs
        leaks = find_leaks(logs, canaries + [tokens["access_token"], tokens["refresh_token"], "gho_fake"])
        assert leaks == []
        # GitHub token was used and not kept on the provider beyond the fake's audit list
        # (the production path discards it immediately). The fake only records the value
        # so the test can assert the real logs never got it.
        assert identity.discarded_tokens
        for value in identity.discarded_tokens:
            assert value not in logs
    finally:
        logger.removeHandler(handler)



_AUTH_EVENT_LINE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z (auth\.[a-z_.]+) ([a-z_]+)$"
)


@contextmanager
def _auth_event_logs():
    """Capture auth event lines using the production logger setup."""
    stream = io.StringIO()
    log = logging.getLogger("personal_brain.auth")
    saved_handlers = list(log.handlers)
    saved_level = log.level
    saved_propagate = log.propagate
    log.handlers.clear()
    configure_auth_logging(stream=stream)
    try:
        yield stream
    finally:
        for handler in list(log.handlers):
            log.removeHandler(handler)
            handler.close()
        log.handlers[:] = saved_handlers
        log.setLevel(saved_level)
        log.propagate = saved_propagate


def _event_lines(stream: io.StringIO, name: str) -> list[str]:
    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    matched = []
    for line in lines:
        found = _AUTH_EVENT_LINE.fullmatch(line)
        assert found, f"unexpected auth log line: {line!r}"
        if found.group(1) == name:
            matched.append(line)
    return matched


def test_refused_login_logs_auth_login_denied(tmp_path, db):
    http, _, _, _ = _client_app(tmp_path, db)
    with _auth_event_logs() as stream:
        denied = http.get("/oauth/github/callback", params={"state": "missing", "code": "x"})
    assert denied.status_code == 403
    lines = _event_lines(stream, LOGIN_DENIED)
    assert len(lines) == 1
    assert lines[0].endswith(f" {LOGIN_DENIED} denied")


def test_successful_login_logs_auth_login_ok(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    with _auth_event_logs() as stream:
        tokens = _full_login(http, provider)
    assert tokens["access_token"]
    lines = _event_lines(stream, LOGIN_OK)
    assert len(lines) == 1
    assert lines[0].endswith(f" {LOGIN_OK} ok")
    blob = stream.getvalue()
    assert tokens["access_token"] not in blob
    assert tokens["refresh_token"] not in blob
    assert tokens["client_id"] not in blob
    assert tokens["client_secret"] not in blob


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_uvicorn_request_logs_stay_hidden(tmp_path):
    port = _free_port()
    log_path = tmp_path / "server.log"
    env = {**os.environ, **_env()}
    log = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "personal_brain.cli",
            "serve",
            "--transport",
            "http",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--records",
            str(EXAMPLES),
            "--db",
            str(tmp_path / "index.db"),
            "--auth",
            "--auth-db",
            str(tmp_path / "auth.db"),
            "--public-url",
            PUBLIC_URL,
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        env=env,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(150):
            try:
                urllib.request.urlopen(f"{base}/health", timeout=1)
                break
            except OSError:
                if proc.poll() is not None:
                    raise RuntimeError(log_path.read_text(encoding="utf-8"))
                time.sleep(0.1)
        else:
            raise RuntimeError("auth server did not start")
        with urllib.request.urlopen(f"{base}/health", timeout=3) as response:
            assert response.status == 200
        try:
            req = urllib.request.Request(
                f"{base}/mcp",
                data=b"{}",
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=3)
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
        else:
            raise AssertionError("POST /mcp without a token should be 401")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log.close()
    logs = log_path.read_text(encoding="utf-8", errors="replace")
    assert "GET /health" not in logs
    assert "POST /mcp" not in logs
    assert "HTTP/1.1" not in logs


def test_private_mode_is_unchanged_without_auth_flag(db):
    server = create_server(db)
    found = str(asyncio.run(server.call_tool("search", {"query": "blood"})))
    assert "exam-2026-04-02-blood" in found


def test_create_client_and_revoke_all(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOKEN_PEPPER", PEPPER)
    auth_db = tmp_path / "auth.db"
    code = main(
        [
            "auth",
            "create-client",
            "--auth-db",
            str(auth_db),
            "--redirect-uri",
            REDIRECT,
            "--max-scopes",
            "brain:health:read,brain:training:read",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    assert "client_id:" in out
    assert "client_secret:" in out
    secret_line = next(line for line in out.splitlines() if line.startswith("client_secret:"))
    secret = secret_line.split(":", 1)[1].strip()
    store = AuthStore(auth_db)
    client_id = next(line for line in out.splitlines() if line.startswith("client_id:")).split(":", 1)[1].strip()
    row = store.get_client(client_id)
    assert row is not None
    assert row.secret_digest == digest(PEPPER, secret)
    assert secret not in (auth_db.read_bytes().decode("latin-1", errors="ignore"))

    assert main(["auth", "revoke-all", "--auth-db", str(auth_db)]) == 0


# --- client_secret_basic on /token and /revoke, and the per-client rate limit ------------------


def _basic(client_id: str, secret: str) -> dict[str, str]:
    raw = f"{client_id}:{secret}".encode()
    return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}


def _refresh_form(refresh_token: str, **extra) -> dict:
    return {"grant_type": "refresh_token", "refresh_token": refresh_token, **extra}


def test_refresh_with_only_basic_credentials_issues_new_tokens(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    response = _form_post(
        http,
        "/token",
        _refresh_form(tokens["refresh_token"]),
        headers=_basic(tokens["client_id"], tokens["client_secret"]),
    )
    assert response.status_code == 200, response.text
    pair = response.json()
    assert pair["access_token"] != tokens["access_token"]
    assert asyncio.run(provider.load_access_token(pair["access_token"])) is not None


def test_revoke_with_only_basic_credentials_revokes_the_token(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    response = _form_post(
        http,
        "/revoke",
        {"token": tokens["access_token"]},
        headers=_basic(tokens["client_id"], tokens["client_secret"]),
    )
    assert response.status_code == 200, response.text
    assert asyncio.run(provider.load_access_token(tokens["access_token"])) is None


def test_basic_with_a_wrong_secret_is_refused(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    response = _form_post(
        http,
        "/token",
        _refresh_form(tokens["refresh_token"]),
        headers=_basic(tokens["client_id"], "wrong-fictional-secret"),
    )
    assert response.status_code == 401


def test_basic_and_a_form_secret_together_are_refused(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    response = _form_post(
        http,
        "/token",
        _refresh_form(tokens["refresh_token"], client_secret=tokens["client_secret"]),
        headers=_basic(tokens["client_id"], tokens["client_secret"]),
    )
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"


def test_basic_and_a_different_form_client_id_are_refused(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    response = _form_post(
        http,
        "/token",
        _refresh_form(tokens["refresh_token"], client_id="another-fictional-client"),
        headers=_basic(tokens["client_id"], tokens["client_secret"]),
    )
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"


def test_basic_with_the_same_form_client_id_is_accepted(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    response = _form_post(
        http,
        "/token",
        _refresh_form(tokens["refresh_token"], client_id=tokens["client_id"]),
        headers=_basic(tokens["client_id"], tokens["client_secret"]),
    )
    assert response.status_code == 200, response.text


def test_malformed_basic_header_is_refused(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    response = _form_post(
        http,
        "/token",
        _refresh_form(tokens["refresh_token"]),
        headers={"Authorization": "Basic not*base64"},
    )
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"


def test_client_secret_post_still_works(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)  # the code exchange already uses the post form
    response = _form_post(http, "/token", _refresh_body(tokens, tokens["refresh_token"]))
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("path", ["/token", "/revoke"])
def test_token_endpoints_refuse_a_body_that_is_not_a_form(tmp_path, db, path):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    response = http.post(path, json=_refresh_body(tokens, tokens["refresh_token"]))
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


@pytest.mark.parametrize("path", ["/token", "/revoke"])
def test_token_endpoints_refuse_a_body_over_16_kib(tmp_path, db, path):
    http, _, _, _ = _client_app(tmp_path, db)
    response = _form_post(http, path, {"grant_type": "refresh_token", "refresh_token": "x" * 17000})
    assert response.status_code == 413


def test_a_flood_with_a_wrong_secret_does_not_block_the_owner_refresh(tmp_path, db):
    """Every request comes from the same peer, as behind a proxy without FORWARDED_ALLOW_IPS."""
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)
    flood = _refresh_form(
        "fictional-refresh-token", client_id=tokens["client_id"], client_secret="wrong-fictional-secret"
    )
    codes = [_form_post(http, "/token", flood).status_code for _ in range(61)]
    assert codes[-1] == 429  # the unauthenticated bucket is spent
    assert 429 not in codes[:60]
    response = _form_post(http, "/token", _refresh_body(tokens, tokens["refresh_token"]))
    assert response.status_code == 200, response.text


def test_the_owner_bucket_still_has_a_limit(tmp_path, db):
    http, provider, _, _ = _client_app(tmp_path, db)
    tokens = _full_login(http, provider)  # one authenticated /token request already
    body = _refresh_body(tokens, "fictional-unknown-refresh-token")
    codes = [_form_post(http, "/token", body).status_code for _ in range(60)]
    assert 429 not in codes[:59]
    assert codes[-1] == 429  # the 61st authenticated request of this client


def test_client_secrets_never_reach_the_logs(tmp_path, db):
    """Basic and post secrets, right or wrong, stay out of every logger."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    saved_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        http, provider, _, _ = _client_app(tmp_path, db)
        tokens = _full_login(http, provider)
        wrong = make_canaries(count=4, prefix="secretcanary")
        refresh = _refresh_form(tokens["refresh_token"])
        _form_post(http, "/token", refresh, headers=_basic(tokens["client_id"], wrong[0]))
        revoke = {"token": tokens["access_token"]}
        _form_post(http, "/revoke", revoke, headers=_basic(tokens["client_id"], wrong[1]))
        _form_post(
            http,
            "/token",
            _refresh_form(tokens["refresh_token"], client_id=tokens["client_id"], client_secret=wrong[2]),
        )
        _form_post(
            http,
            "/token",
            _refresh_form(tokens["refresh_token"], client_secret=wrong[3]),
            headers=_basic(tokens["client_id"], tokens["client_secret"]),
        )
        good = _form_post(
            http,
            "/token",
            _refresh_form(tokens["refresh_token"]),
            headers=_basic(tokens["client_id"], tokens["client_secret"]),
        )
        assert good.status_code == 200, good.text
        logs = stream.getvalue()
        secrets_sent = wrong + [tokens["client_secret"], digest(PEPPER, tokens["client_secret"])]
        assert find_leaks(logs, secrets_sent) == []
    finally:
        root.removeHandler(handler)
        root.setLevel(saved_level)


def test_public_mode_checks_origin_and_host_after_the_token(tmp_path, db):
    """`serve --auth` passes these settings (test_transport_security.py checks the wiring)."""
    from personal_brain.cli import public_transport_security

    config = _config(tmp_path)
    server, provider = build_authenticated_server(db, config, None, github=FakeGitHubIdentity(ALLOWED_ID))
    app = wrap_app(
        server.streamable_http_app(
            host="0.0.0.0", transport_security=public_transport_security(PUBLIC_URL)
        ),
        config.token_pepper,
        provider.store,
    )
    http = TestClient(app, base_url=PUBLIC_URL)
    tokens = _full_login(http, provider)
    initialize = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                   "clientInfo": {"name": "fictional-client", "version": "0"}},
    }

    def status(**headers):
        return http.post("/mcp", json=initialize, headers={
            "Authorization": f"Bearer {tokens['access_token']}",
            "Accept": "application/json, text/event-stream", **headers,
        }).status_code

    with http:
        assert status() == 200  # server-side clients send no Origin
        assert status(Origin=PUBLIC_URL) == 200
        assert status(Origin="https://rebinding.example.invalid") == 403
        assert status(Origin="null") == 403
        assert status(Host="rebinding.example.invalid") == 421
