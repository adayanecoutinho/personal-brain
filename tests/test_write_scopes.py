"""Write scopes, consent and `auth set-scopes` (ADR 017, section 2)."""

from __future__ import annotations

import argparse

from writehelpers import PEPPER

from personal_brain.auth.cli import run_auth_command
from personal_brain.auth.pages import consent_page
from personal_brain.auth.scopes import (
    ALL_SCOPES,
    READ_SCOPES,
    domains_from_scopes,
    write_domains_from_scopes,
)
from personal_brain.auth.security import digest
from personal_brain.auth.store import AuthStore
from personal_brain.cli import main


def test_write_scopes_exist_and_need_read():
    assert "brain:health:write" in ALL_SCOPES and "brain:training:write" in ALL_SCOPES
    assert write_domains_from_scopes(["brain:health:write"]) == []
    assert write_domains_from_scopes(["brain:health:write", "brain:health:read"]) == ["health"]
    # A write scope never grants reading.
    assert domains_from_scopes(["brain:health:write"]) == []


def test_consent_page_lists_write_scopes_unchecked():
    page = consent_page(
        action="/oauth/consent?request=x",
        csrf="c",
        scopes=["brain:health:write", "brain:health:read", "brain:training:read"],
        client_id="client",
        redirect_host="claude.ai",
    )
    assert 'value="brain:health:write"' in page
    assert "health: gravar" in page
    assert "checked" not in page
    assert page.index('value="brain:health:read"') < page.index('value="brain:health:write"')


def test_create_client_defaults_to_read_scopes(tmp_path, capsys):
    db = tmp_path / "auth.db"
    args = argparse.Namespace(
        auth_command="create-client", auth_db=db, redirect_uri="https://claude.ai/cb",
        max_scopes=",".join(READ_SCOPES),
    )
    assert run_auth_command(args, {"TOKEN_PEPPER": PEPPER}) == 0
    out = capsys.readouterr().out
    client_id = out.split("client_id: ")[1].split()[0]
    assert AuthStore(db).get_client(client_id).max_scopes == list(READ_SCOPES)


def _client(db, scopes):
    store = AuthStore(db)
    store.add_client("fictional-client", digest(PEPPER, "fictional-secret"), ["https://claude.ai/cb"], scopes)
    return store


def test_set_scopes_changes_scopes_without_a_new_secret(tmp_path, capsys):
    db = tmp_path / "auth.db"
    store = _client(db, list(READ_SCOPES))
    before = store.get_client("fictional-client")
    code = main([
        "auth", "set-scopes", "--auth-db", str(db), "--client-id", "fictional-client",
        "--max-scopes", "brain:health:read,brain:health:write,brain:training:read",
    ])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == "ok\n"
    assert "fictional-client" not in captured.out + captured.err
    after = store.get_client("fictional-client")
    assert after.secret_digest == before.secret_digest
    assert after.redirect_uris == before.redirect_uris
    assert after.max_scopes == ["brain:health:read", "brain:health:write", "brain:training:read"]


def test_set_scopes_needs_no_pepper(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("TOKEN_PEPPER", raising=False)
    db = tmp_path / "auth.db"
    _client(db, list(READ_SCOPES))
    assert main(["auth", "set-scopes", "--auth-db", str(db), "--client-id", "fictional-client",
                 "--max-scopes", "brain:training:read"]) == 0
    assert capsys.readouterr().out == "ok\n"


def test_set_scopes_refuses_unknown_client_and_scopes(tmp_path, capsys):
    db = tmp_path / "auth.db"
    store = _client(db, list(READ_SCOPES))
    base = ["auth", "set-scopes", "--auth-db", str(db)]
    assert main([*base, "--client-id", "nobody", "--max-scopes", "brain:health:read"]) == 1
    assert main([*base, "--client-id", "fictional-client", "--max-scopes", "brain:admin"]) == 1
    assert main([*base, "--client-id", "fictional-client", "--max-scopes", "brain:health:write"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert store.get_client("fictional-client").max_scopes == list(READ_SCOPES)


def test_consent_grants_only_the_write_scopes_that_were_checked(tmp_path, db):
    from test_oauth import (
        _authorize,
        _client_app,
        _consent,
        _pkce,
        _register_client,
        _token,
    )

    http, provider, _, _ = _client_app(tmp_path, db)
    client_id, secret = _register_client(provider, scopes=list(ALL_SCOPES))
    requested = "brain:health:read brain:health:write brain:training:read brain:training:write"

    verifier, challenge = _pkce()
    state = _authorize(http, client_id, challenge, requested)
    code = _consent(http, provider, state, grant=["brain:health:read", "brain:health:write"])
    tokens = _token(http, client_id, secret, code, verifier)
    assert set(tokens["scope"].split()) == {"brain:health:read", "brain:health:write"}

    verifier, challenge = _pkce()
    state = _authorize(http, client_id, challenge, requested)
    code = _consent(http, provider, state, grant=["brain:health:read"], github_code="gh-code-2")
    tokens = _token(http, client_id, secret, code, verifier)
    assert tokens["scope"] == "brain:health:read"
