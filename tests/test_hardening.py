"""Corrections from the review of PR #7 (pedido 032). Fictional data only."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import subprocess
import sys

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient
from writehelpers import (
    ALLOWED_ID,
    PEPPER,
    PUBLIC_URL,
    auth_server,
    commit_count,
    entry,
    make_repo,
    make_writer,
)

from personal_brain import attachment_routes, events
from personal_brain.auth.app import wrap_app
from personal_brain.auth.cli import run_auth_command
from personal_brain.auth.middleware import RateLimitMiddleware
from personal_brain.auth.store import AuthStore, TokenRow
from personal_brain.gitrepo import GitError, GitRepo
from personal_brain.index import build_index
from personal_brain.migrate import plan_migration, run_migration
from personal_brain.records import (
    DOMAINS,
    attachment_path,
    parse_record,
    validate_records,
)
from personal_brain.search import read_entry
from personal_brain.uploads import (
    CLAIM_TTL_SECONDS,
    PurgeScheduler,
    UploadStore,
)

ALL = sorted(DOMAINS)
SUBJECT = str(ALLOWED_ID)
PDF = b"%PDF-1.4\n% fictional original\n%%EOF\n"
CANARY_PATH = "/srv/CANARYPATH-diagnosis/secret-record.md"


class Clock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


def _call(server, tool, args, scopes=("brain:health:read", "brain:health:write")):
    token = AccessToken(token="t", client_id="c", scopes=list(scopes), subject=SUBJECT)
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        result = asyncio.run(server.call_tool(tool, args))
    finally:
        auth_context_var.reset(reset)
    return json.loads(result.content[0].text)


def _setup(tmp_path, clock=None):
    clock = clock or Clock()
    store = UploadStore(tmp_path / "uploads", PEPPER, clock=clock)
    server, writer, root, repo, db = auth_server(tmp_path, uploads=store)
    http = TestClient(wrap_app(server.streamable_http_app(), PEPPER), base_url=PUBLIC_URL)
    return server, http, writer, root, repo, db, store, clock


def _upload(http, url, data=PDF):
    return http.post(url.removeprefix(PUBLIC_URL), files={"file": ("a.pdf", data, "application/pdf")})


def _staged(store, domain="health", subject=SUBJECT):
    created = store.create_upload(domain, subject)
    token, upload_id = created
    attempt = store.begin_upload(token)
    store.incoming_path(attempt).write_bytes(PDF)
    store.stage(attempt, "application/pdf")
    return upload_id


# --- 1. exfiltration -------------------------------------------------------------------


def test_a_received_upload_older_than_30_minutes_is_refused(tmp_path):
    server, http, _writer, _root, repo, _db, _store, clock = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    assert _upload(http, link["url"]).status_code == 200
    clock.now += CLAIM_TTL_SECONDS + 1
    before = commit_count(repo)
    assert _call(server, "add_entry", {**entry(), "attachments": [link["upload_id"]]}) == {
        "error": "upload_expired"
    }
    assert commit_count(repo) == before


# --- 2. ref -----------------------------------------------------------------------------


def test_log_ref_is_a_keyed_hmac_and_absent_without_a_key():
    events.set_ref_key(None)
    assert events.record_ref("2026-07-14-fictional-aaaa") is None
    events.set_ref_key("key-one")
    one = events.record_ref("2026-07-14-fictional-aaaa")
    events.set_ref_key("key-two")
    two = events.record_ref("2026-07-14-fictional-aaaa")
    events.set_ref_key(None)
    assert len(one) == 16 and one != two


# --- 3. unexpected errors -------------------------------------------------------------


@pytest.mark.parametrize("error", [OSError(2, "No such file", CANARY_PATH), sqlite3.Error(f"unable to open {CANARY_PATH}")])
def test_unexpected_errors_never_reach_stderr_with_a_path(tmp_path, capfd, monkeypatch, error):
    stream_handler_count = len(events.logger.handlers)
    events.configure_event_logging(stream=sys.stderr)
    try:
        server, http, _writer, _root, _repo, _db, store, _ = _setup(tmp_path)
        link = _call(server, "create_upload_link", {"domain": "health"})
        _upload(http, link["url"])

        def boom(*_args, **_kwargs):
            raise error

        monkeypatch.setattr(store, "staged", boom)
        add = _call(server, "add_entry", {**entry(), "attachments": [link["upload_id"]]})
        monkeypatch.setattr("personal_brain.writes.validate_records", boom)
        confirm = _call(server, "confirm_entry", {"id": "fu-2026-05-allergy"})
    finally:
        for handler in events.logger.handlers[stream_handler_count:]:
            events.logger.removeHandler(handler)
    assert add == {"error": "internal_error"}
    assert confirm == {"error": "internal_error"}
    captured = capfd.readouterr()
    assert "CANARYPATH" not in captured.err + captured.out
    assert "Traceback" not in captured.err
    assert "entry.rejected internal_error" in captured.err


def test_an_error_after_the_commit_cannot_duplicate_a_record(tmp_path, monkeypatch):
    server, http, writer, _root, repo, _db, store, _ = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    _upload(http, link["url"])
    before = commit_count(repo)

    def broken(*_args, **_kwargs):
        raise sqlite3.Error(f"disk I/O error at {CANARY_PATH}")

    monkeypatch.setattr(store, "drop_staged", broken)
    monkeypatch.setattr(writer.refresher, "rebuild", broken)
    first = _call(server, "add_entry", {**entry(), "attachments": [link["upload_id"]]})
    assert "error" not in first  # the commit landed: it is reported as a success
    second = _call(server, "add_entry", {**entry(), "attachments": [link["upload_id"]]})
    assert second == {"error": "upload_not_received"}
    assert commit_count(repo) == before + 1


def test_a_failed_commit_releases_the_upload_for_a_retry(tmp_path, monkeypatch):
    server, http, _writer, _root, _repo, _db, _store, _ = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    _upload(http, link["url"])
    real_run = GitRepo.run

    def failing_run(self, *args):
        if args and args[0] == "commit":
            raise GitError("git_failed")
        return real_run(self, *args)

    monkeypatch.setattr(GitRepo, "run", failing_run)
    assert _call(server, "add_entry", {**entry(), "attachments": [link["upload_id"]]}) == {"error": "commit_failed"}
    monkeypatch.setattr(GitRepo, "run", real_run)
    assert "error" not in _call(server, "add_entry", {**entry(), "attachments": [link["upload_id"]]})


# --- 4. routes without a token -----------------------------------------------------------


def test_upload_post_does_not_purge(tmp_path, monkeypatch):
    server, http, _writer, _root, _repo, _db, store, _ = _setup(tmp_path)
    calls = []
    monkeypatch.setattr(store, "purge", lambda: calls.append(1) or 0)
    link = _call(server, "create_upload_link", {"domain": "health"})
    assert _upload(http, link["url"]).status_code == 200
    assert calls == []


@pytest.mark.parametrize("prefix", ["/upload/", "/download/"])
def test_token_routes_are_rate_limited_by_prefix(prefix):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    http = TestClient(RateLimitMiddleware(app, max_requests=3))
    codes = [http.get(f"{prefix}token-{n}").status_code for n in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert http.get("/health").status_code == 200


async def _ok_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b""})


@pytest.mark.parametrize("path", ["/revoke", "/oauth/consent", "/authorize", "/oauth/github/callback"])
def test_revoke_consent_and_login_routes_are_rate_limited(path):
    http = TestClient(RateLimitMiddleware(_ok_app, max_requests=2))
    send = http.post if path == "/revoke" else http.get
    assert [send(path).status_code for _ in range(3)] == [200, 200, 429]


def test_basic_credentials_count_as_the_client_bucket_only_with_the_right_secret():
    import base64

    seen = []

    def is_authentic(client_id, secret):
        seen.append((client_id, secret))
        return (client_id, secret) == ("fictional-client", "right-secret")

    http = TestClient(RateLimitMiddleware(_ok_app, max_requests=2, is_authentic_client=is_authentic))

    def post(secret):
        raw = base64.b64encode(f"fictional-client:{secret}".encode()).decode()
        return http.post(
            "/token",
            content=b"grant_type=refresh_token",
            headers={"Authorization": f"Basic {raw}", "Content-Type": "application/x-www-form-urlencoded"},
        ).status_code

    assert [post("wrong-secret") for _ in range(3)] == [200, 200, 429]
    assert [post("right-secret") for _ in range(3)] == [200, 200, 429]
    assert ("fictional-client", "right-secret") in seen


def test_rate_limit_refuses_a_streamed_body_over_16_kib_without_content_length():
    import asyncio

    from personal_brain.auth.middleware import MAX_FORM_BYTES

    sent = []
    chunks = [b"a" * 8192, b"a" * 8192, b"a" * 8192]

    async def receive():
        body = chunks.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "method": "POST", "path": "/token", "client": ("127.0.0.1", 50000),
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
    }
    asyncio.run(RateLimitMiddleware(_ok_app)(scope, receive, send))
    assert 3 * 8192 > MAX_FORM_BYTES
    assert sent[0]["status"] == 413


def test_idle_rate_limit_buckets_are_dropped(monkeypatch):
    from personal_brain.auth import middleware

    now = [1000.0]
    monkeypatch.setattr(middleware.time, "monotonic", lambda: now[0])
    limiter = RateLimitMiddleware(_ok_app, window_seconds=60)
    for n in range(middleware.MAX_IDLE_BUCKETS):
        assert limiter._allow((f"fictional-peer-{n}", "/authorize"))
    now[0] += 61  # every bucket so far is idle
    assert limiter._allow(("fictional-peer-new", "/authorize"))
    assert limiter._allow(("fictional-peer-newer", "/authorize"))
    assert len(limiter._hits) <= 2


def test_multipart_never_uses_a_temp_file_outside_the_uploads_volume(tmp_path, monkeypatch):
    import tempfile

    import starlette.formparsers

    def forbidden(*_args, **_kwargs):
        raise AssertionError("temporary file outside /data/uploads")

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", forbidden)
    monkeypatch.setattr(tempfile, "SpooledTemporaryFile", forbidden)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", forbidden)
    server, http, _writer, _root, _repo, _db, store, _ = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    assert _upload(http, link["url"]).status_code == 200
    assert store.staged(link["upload_id"], "health", SUBJECT).path.parent == tmp_path / "uploads" / "staging"


# --- 5. hourly purge -------------------------------------------------------------------------


def test_hourly_purge_with_a_simulated_clock(tmp_path):
    wall = Clock()
    store = UploadStore(tmp_path / "uploads", PEPPER, clock=wall)
    upload_id = _staged(store)
    staged = tmp_path / "uploads" / "staging" / upload_id
    ticks = Clock(0.0)
    scheduler = PurgeScheduler(store, clock=ticks)
    assert scheduler.tick() is True  # first tick purges at once
    ticks.now += 1800
    assert scheduler.tick() is False  # not before an hour
    wall.now += CLAIM_TTL_SECONDS + 1
    ticks.now += 1800
    assert staged.exists()
    assert scheduler.tick() is True
    assert not staged.exists()


def test_purge_thread_starts_and_stops(tmp_path):
    store = UploadStore(tmp_path / "uploads", PEPPER)
    scheduler = PurgeScheduler(store)
    scheduler.start(poll_seconds=0.01)
    scheduler.stop()
    assert scheduler._last is not None


# --- 6. staging limits -------------------------------------------------------------------------


def test_at_most_five_pending_upload_links_per_subject(tmp_path):
    server, *_ = _setup(tmp_path)
    links = [_call(server, "create_upload_link", {"domain": "health"}) for _ in range(5)]
    assert all("url" in link for link in links)
    assert _call(server, "create_upload_link", {"domain": "health"}) == {"error": "too_many_pending_uploads"}


def test_uploads_are_refused_when_staging_is_full(tmp_path, monkeypatch):
    server, http, _writer, _root, _repo, _db, _store, _ = _setup(tmp_path)
    monkeypatch.setattr(attachment_routes, "MAX_STAGING_BYTES", len(PDF) * 2)
    first = _call(server, "create_upload_link", {"domain": "health"})
    assert _upload(http, first["url"], PDF + b"\x00" * len(PDF)).status_code == 200  # fills it
    second = _call(server, "create_upload_link", {"domain": "health"})
    response = _upload(http, second["url"])
    assert response.status_code == 507
    assert "staging_full" not in response.text  # a message for the owner, not a code
    assert len(list((tmp_path / "uploads" / "staging").iterdir())) == 1


# --- 7. symlinks ----------------------------------------------------------------------------------


def test_a_symlink_to_a_file_outside_the_folder_is_refused(tmp_path):
    root, _repo = make_repo(tmp_path)
    outside = tmp_path / "outside-secret.pdf"
    outside.write_bytes(PDF)
    folder = root / "health" / "attachments"
    folder.mkdir()
    (folder / "2026-01-20-link0001.pdf").symlink_to(outside)
    (folder / "2026-01-20-real0001.pdf").write_bytes(PDF)
    rel = "health/prescriptions/2026-01-20-omeprazole.md"
    text = (root / rel).read_text(encoding="utf-8").replace(
        "review_status: confirmed\n",
        "review_status: confirmed\nattachments:\n- 2026-01-20-link0001.pdf\n- 2026-01-20-real0001.pdf\n",
    )
    (root / rel).write_text(text, encoding="utf-8")

    assert attachment_path(root, "health", "2026-01-20-link0001.pdf") is None
    records, errors = validate_records(root)
    assert [e.code for e in errors] == ["invalid_attachment"]
    [record] = [r for r in records if r.id == "rx-2026-01-20-omeprazole"]
    assert record.attachments == ("2026-01-20-real0001.pdf",)
    db = tmp_path / "index.db"
    build_index(root, db)
    assert [a["name"] for a in read_entry(db, record.id)["attachments"]] == ["2026-01-20-real0001.pdf"]

    store = UploadStore(tmp_path / "uploads", PEPPER)
    token = store.create_download(record.id, "health", "2026-01-20-link0001.pdf")
    assert attachment_routes._download_target(store, root, token) is None


def test_a_symlinked_attachments_folder_is_refused(tmp_path):
    root, _repo = make_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.pdf").write_bytes(PDF)
    (root / "health" / "attachments").symlink_to(elsewhere, target_is_directory=True)
    assert attachment_path(root, "health", "a.pdf") is None


def test_add_entry_refuses_a_symlinked_attachments_folder(tmp_path):
    server, http, _writer, root, _repo, _db, _store, _ = _setup(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (root / "health" / "attachments").symlink_to(elsewhere, target_is_directory=True)
    link = _call(server, "create_upload_link", {"domain": "health"})
    _upload(http, link["url"])
    assert _call(server, "add_entry", {**entry(), "attachments": [link["upload_id"]]}) == {
        "error": "invalid_attachment"
    }
    assert list(elsewhere.iterdir()) == []


# --- 8. commit that lands but errors; stale index.lock -----------------------------------------


def test_a_commit_that_landed_despite_an_error_is_kept(tmp_path, monkeypatch):
    writer, root, repo, _db = make_writer(tmp_path)
    before = commit_count(repo)
    real_run = GitRepo.run

    def run_then_fail(self, *args):
        out = real_run(self, *args)
        if args and args[0] == "commit":
            raise GitError("git_failed")  # e.g. a crash after the commit was written
        return out

    monkeypatch.setattr(GitRepo, "run", run_then_fail)
    result = writer.add_entry(**entry(), write_domains=ALL, subject="local")
    monkeypatch.setattr(GitRepo, "run", real_run)
    assert "error" not in result
    assert (root / result["source"]).is_file()
    assert commit_count(repo) == before + 1
    assert repo.run("status", "--porcelain") == ""


def test_a_stale_index_lock_is_reported_and_left_alone(tmp_path):
    writer, root, repo, _db = make_writer(tmp_path)
    lock = repo.git_dir() / "index.lock"
    lock.write_text("", encoding="utf-8")
    files_before = sorted(p for p in root.rglob("*") if ".git" not in p.parts)
    assert writer.add_entry(**entry(), write_domains=ALL, subject="local") == {"error": "repo_locked"}
    assert writer.confirm_entry("fu-2026-05-allergy", read_domains=ALL, write_domains=ALL) == {
        "error": "repo_locked"
    }
    assert lock.exists()
    assert sorted(p for p in root.rglob("*") if ".git" not in p.parts) == files_before


# --- 9. --writable without auth --------------------------------------------------------------------


def test_writable_http_without_auth_only_on_loopback(tmp_path, capsys):
    from personal_brain.cli import main

    root, _repo = make_repo(tmp_path)
    code = main([
        "serve", "--db", str(tmp_path / "x.db"), "--records", str(root), "--writable",
        "--transport", "http", "--host", "0.0.0.0",
    ])
    assert code == 1
    assert "only listens on 127.0.0.1 or localhost" in capsys.readouterr().err


# --- 10. revoke-all ------------------------------------------------------------------------------------


def test_revoke_all_invalidates_upload_and_download_links(tmp_path):
    server, http, _writer, _root, _repo, _db, _store, _ = _setup(tmp_path)
    open_link = _call(server, "create_upload_link", {"domain": "health"})
    staged_link = _call(server, "create_upload_link", {"domain": "health"})
    _upload(http, staged_link["url"])
    used_link = _call(server, "create_upload_link", {"domain": "health"})
    _upload(http, used_link["url"])
    added = _call(server, "add_entry", {**entry(), "attachments": [used_link["upload_id"]]})
    download = _call(server, "create_download_link", {"id": added["id"], "name": added["attachments"][0]})
    assert http.get(download["url"].removeprefix(PUBLIC_URL)).status_code == 200

    AuthStore(tmp_path / "auth.db")
    args = argparse.Namespace(auth_command="revoke-all", auth_db=tmp_path / "auth.db", uploads=tmp_path / "uploads")
    assert run_auth_command(args, {"TOKEN_PEPPER": PEPPER}) == 0

    assert http.get(open_link["url"].removeprefix(PUBLIC_URL)).status_code == 410
    assert _upload(http, open_link["url"]).status_code == 410
    assert http.get(download["url"].removeprefix(PUBLIC_URL)).status_code == 404
    assert _call(server, "add_entry", {**entry(), "attachments": [staged_link["upload_id"]]}) == {
        "error": "upload_not_received"
    }
    assert not list((tmp_path / "uploads" / "staging").iterdir())



def _token(name: str, revoked: bool = False) -> TokenRow:
    return TokenRow(
        token_digest=f"digest-{name}",
        client_id="fictional-client",
        scopes=["brain:training:read"],
        expires_at=4_000_000_000,
        resource=PUBLIC_URL,
        subject="1",
        family_id=f"family-{name}",
        revoked=revoked,
    )


@pytest.mark.parametrize(
    "command",
    [
        ["revoke-all"],
        ["set-scopes", "--client-id", "fictional-client", "--max-scopes", "brain:training:read"],
    ],
)
def test_admin_commands_on_a_wrong_auth_db_change_nothing(tmp_path, capsys, command):
    """A typo in --auth-db fails and creates no empty database that would hide the mistake."""
    missing = tmp_path / "typo" / "auth.db"
    args = argparse.Namespace(
        auth_command=command[0],
        auth_db=missing,
        uploads=None,
        client_id="fictional-client",
        max_scopes="brain:training:read",
    )
    assert run_auth_command(args, {"TOKEN_PEPPER": PEPPER}) == 1
    assert "nothing was changed" in capsys.readouterr().err
    assert not missing.exists() and not missing.parent.exists()


def test_revoke_all_with_a_wrong_uploads_folder_changes_nothing(tmp_path, capsys):
    """An explicit --uploads that does not exist fails before any token is revoked."""
    store = AuthStore(tmp_path / "auth.db")
    store.save_access_token(_token("live"))
    missing = tmp_path / "typo" / "uploads"
    args = argparse.Namespace(auth_command="revoke-all", auth_db=tmp_path / "auth.db", uploads=missing)
    assert run_auth_command(args, {"TOKEN_PEPPER": PEPPER}) == 1
    assert "nothing was changed" in capsys.readouterr().err
    assert not missing.exists() and not missing.parent.exists()
    assert store.get_access_token("digest-live").revoked is False


def test_revoke_all_with_an_uploads_folder_without_its_database_changes_nothing(tmp_path, capsys):
    """An existing --uploads folder without uploads.db fails and gains no staging folder or database."""
    store = AuthStore(tmp_path / "auth.db")
    store.save_access_token(_token("live"))
    empty = tmp_path / "empty-uploads"
    empty.mkdir()
    args = argparse.Namespace(auth_command="revoke-all", auth_db=tmp_path / "auth.db", uploads=empty)
    assert run_auth_command(args, {"TOKEN_PEPPER": PEPPER}) == 1
    assert "nothing was changed" in capsys.readouterr().err
    assert list(empty.iterdir()) == []
    assert store.get_access_token("digest-live").revoked is False


def test_revoke_all_prints_how_many_tokens_and_links_it_revoked(tmp_path, capsys):
    store = AuthStore(tmp_path / "auth.db")
    store.save_access_token(_token("a1"))
    store.save_access_token(_token("a2"))
    store.save_access_token(_token("a3", revoked=True))
    store.save_refresh_token(_token("r1"))
    uploads = UploadStore(tmp_path / "uploads", PEPPER)
    uploads.create_upload("health", "1")
    uploads.create_download("fictional-record", "health", "file.pdf")
    args = argparse.Namespace(auth_command="revoke-all", auth_db=tmp_path / "auth.db", uploads=tmp_path / "uploads")
    assert run_auth_command(args, {"TOKEN_PEPPER": PEPPER}) == 0
    err = capsys.readouterr().err
    assert "revoked 2 access and 1 refresh tokens" in err
    assert "revoked 1 upload and 1 download links" in err
    assert all(store.get_access_token(f"digest-{n}").revoked for n in ("a1", "a2", "a3"))
    assert store.get_refresh_token("digest-r1").revoked is True
    # A second run finds nothing live, so the counts say so.
    assert run_auth_command(args, {"TOKEN_PEPPER": PEPPER}) == 0
    assert "revoked 0 access and 0 refresh tokens" in capsys.readouterr().err

# --- minor: git flags, download links, migration, check-deploy ---------------------------------


def test_git_runs_without_fsmonitor_and_system_attributes(tmp_path, monkeypatch):
    seen = {}
    real = subprocess.run

    def spy(command, **kwargs):
        seen["command"], seen["env"] = command, kwargs["env"]
        return real(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    _root, repo = make_repo(tmp_path)
    repo.head()
    assert "core.fsmonitor=false" in seen["command"]
    assert seen["env"]["GIT_ATTR_NOSYSTEM"] == "1"
    assert isinstance(seen["command"], list)


def test_download_links_store_no_subject(tmp_path):
    store = UploadStore(tmp_path / "uploads", PEPPER)
    with sqlite3.connect(tmp_path / "uploads" / "uploads.db") as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(download_links)")]
    assert "subject" not in columns
    assert store.create_download("x-id", "health", "a.pdf")


def _vault(tmp_path, key_line: str):
    root, repo = make_repo(tmp_path)
    folder = root / "health" / "attachments"
    folder.mkdir()
    (folder / "scan-a.pdf").write_bytes(PDF)
    rel = "health/encounters/2026-01-20-gastroenterology.md"
    path = root / rel
    text = path.read_text(encoding="utf-8").replace("review_status: confirmed\n", f"review_status: confirmed\n{key_line}\n")
    path.write_text(text + "\n![[../attachments/scan-a.pdf]]\n", encoding="utf-8")
    repo.commit([rel, "health/attachments/scan-a.pdf"], "fictional vault")
    return root, repo, rel


@pytest.mark.parametrize("key_line", ["attachments: []", "attachments: null", "attachments:", "attachments: ~"])
def test_migration_replaces_an_empty_attachments_key(tmp_path, key_line):
    root, _repo, rel = _vault(tmp_path, key_line)
    run_migration(root)
    text = (root / rel).read_text(encoding="utf-8")
    assert text.count("attachments:") == 1
    assert parse_record(text, rel).attachments == ("scan-a.pdf",)


def test_migration_restores_files_on_value_error(tmp_path, monkeypatch):
    root, repo = make_repo(tmp_path)
    folder = root / "health" / "attachments"
    folder.mkdir()
    (folder / "scan-a.pdf").write_bytes(PDF)
    rels = ["health/encounters/2026-01-20-gastroenterology.md", "health/encounters/2026-03-12-dermatology.md"]
    originals = {}
    for rel in rels:
        path = root / rel
        path.write_text(path.read_text(encoding="utf-8") + "\n[[../attachments/scan-a.pdf]]\n", encoding="utf-8")
        originals[rel] = path.read_bytes()
    repo.commit([*rels, "health/attachments/scan-a.pdf"], "fictional vault")
    from personal_brain import migrate

    real = migrate._check_only_front_matter
    calls = []

    def fail_second(old, new, rel, names):
        calls.append(rel)
        if len(calls) == 2:
            raise ValueError("fictional failure")
        return real(old, new, rel, names)

    monkeypatch.setattr(migrate, "_check_only_front_matter", fail_second)
    head = repo.head()
    with pytest.raises(ValueError):
        run_migration(root)
    for rel in rels:
        assert (root / rel).read_bytes() == originals[rel]
    assert repo.head() == head and repo.run("status", "--porcelain") == ""
    assert plan_migration(root).counts()["records_changed"] == 2


def test_check_deploy_refuses_any_writable_mount_on_the_private_service():
    import yaml as pyyaml
    from test_oauth import _load_check_deploy

    root, module = _load_check_deploy()
    compose = pyyaml.safe_load((root / "docker-compose.example.yml").read_text(encoding="utf-8"))
    private = compose["services"]["brain-private"]
    private["volumes"] = [*private["volumes"], "/srv/elsewhere:/mnt/data"]
    assert "brain-private must mount /mnt/data read-only (:ro)" in module.check(compose, "public")
    private["volumes"] = ["records:/data/records:ro", "index-private:/data/index", "/srv/x:/mnt/x:ro"]
    assert module.check(compose, "public") == []


# --- second review (pedido 032) ------------------------------------------------------------------

BOUNDARY = "fictionalboundary"
MULTIPART = {"content-type": f"multipart/form-data; boundary={BOUNDARY}"}
FILE_HEAD = (
    f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="a.pdf"\r\n'
    "Content-Type: application/pdf\r\n\r\n"
).encode()
CLOSING = f"\r\n--{BOUNDARY}--\r\n".encode()


def _incoming(tmp_path):
    return list((tmp_path / "uploads" / "staging").glob(".incoming-*"))


def test_a_complete_body_is_accepted(tmp_path):
    server, http, *_ = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    assert http.post(link["url"].removeprefix(PUBLIC_URL), content=FILE_HEAD + PDF + CLOSING, headers=MULTIPART).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        FILE_HEAD + PDF,  # cut inside the file, no closing boundary
        FILE_HEAD + PDF + f"\r\n--{BOUNDARY}".encode(),  # cut at the boundary line
        FILE_HEAD + PDF + f"\r\n--{BOUNDARY}\r\n".encode(),  # part ended, message not closed
    ],
    ids=["no-boundary", "cut-boundary", "message-not-closed"],
)
def test_a_truncated_body_is_not_a_received_upload(tmp_path, body):
    server, http, *_ = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    response = http.post(link["url"].removeprefix(PUBLIC_URL), content=body, headers=MULTIPART)
    assert response.status_code == 400
    assert _incoming(tmp_path) == []
    assert not [p for p in (tmp_path / "uploads" / "staging").iterdir()]
    assert _call(server, "add_entry", {**entry(), "attachments": [link["upload_id"]]}) == {
        "error": "upload_not_received"
    }


def _asgi_scope(path):
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "server": ("brain.example.invalid", 443), "client": ("127.0.0.1", 50000),
        "headers": [(b"host", b"brain.example.invalid"), (b"content-type", MULTIPART["content-type"].encode())],
    }


def test_a_cancelled_upload_leaves_no_incoming_file(tmp_path):
    server, *_ = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    app = wrap_app(server.streamable_http_app(), PEPPER)

    async def scenario():
        sent = False
        hang = asyncio.Event()

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": FILE_HEAD + PDF, "more_body": True}
            await hang.wait()  # the phone stops talking, the request is cancelled
            return {"type": "http.disconnect"}

        async def send(_message):
            return None

        task = asyncio.ensure_future(app(_asgi_scope(link["url"].removeprefix(PUBLIC_URL)), receive, send))
        for _ in range(200):
            if _incoming(tmp_path):
                break
            await asyncio.sleep(0.01)
        assert _incoming(tmp_path), "the partial file should exist while the body is arriving"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert _incoming(tmp_path) == []


def test_a_failed_purge_logs_an_event_without_a_path(tmp_path, monkeypatch):
    stream = __import__("io").StringIO()
    count = len(events.logger.handlers)
    events.configure_event_logging(stream=stream)
    try:
        store = UploadStore(tmp_path / "uploads", PEPPER)

        def boom():
            raise OSError(2, "No such file", CANARY_PATH)

        monkeypatch.setattr(store, "purge", boom)
        assert PurgeScheduler(store, clock=Clock(0.0)).tick() is True  # the loop goes on
    finally:
        for handler in events.logger.handlers[count:]:
            events.logger.removeHandler(handler)
    assert "uploads.purge_failed error" in stream.getvalue()
    assert "CANARYPATH" not in stream.getvalue()


def test_an_unclaimed_upload_is_purged_after_30_minutes_not_24_hours(tmp_path):
    wall = Clock()
    store = UploadStore(tmp_path / "uploads", PEPPER, clock=wall)
    upload_id = _staged(store)
    wall.now += CLAIM_TTL_SECONDS - 1
    assert store.purge() == 0
    wall.now += 2
    assert store.purge() == 1
    assert not (tmp_path / "uploads" / "staging" / upload_id).exists()


def test_a_symlinked_domain_folder_is_refused(tmp_path):
    root, _repo = make_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    root.joinpath("health").rename(elsewhere)
    (elsewhere / "attachments").mkdir()
    (elsewhere / "attachments" / "a.pdf").write_bytes(PDF)
    (root / "health").symlink_to(elsewhere, target_is_directory=True)
    from personal_brain.records import attachments_dir

    assert attachments_dir(root, "health") is None
    assert attachment_path(root, "health", "a.pdf") is None


def test_the_log_ref_is_prefixed_for_domain_separation():
    import hashlib
    import hmac

    record_id = "2026-07-14-fictional-aaaa"
    events.set_ref_key("key-one")
    try:
        ref = events.record_ref(record_id)
    finally:
        events.set_ref_key(None)
    expected = hmac.new(b"key-one", b"log-ref:" + record_id.encode(), hashlib.sha256).hexdigest()[:16]
    bare = hmac.new(b"key-one", record_id.encode(), hashlib.sha256).hexdigest()[:16]
    assert ref == expected and ref != bare


def test_the_pending_limit_holds_across_concurrent_stores(tmp_path):
    import threading

    stores = [UploadStore(tmp_path / "uploads", PEPPER) for _ in range(4)]  # separate locks
    results = []
    gate = threading.Barrier(12)

    def worker(store):
        gate.wait()
        results.append(store.create_upload("health", SUBJECT))

    threads = [threading.Thread(target=worker, args=(stores[n % 4],)) for n in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(isinstance(r, tuple) for r in results) == 5
    assert results.count("too_many_pending_uploads") == 7


def test_limited_receive_is_gone():
    assert not hasattr(attachment_routes, "limited_receive")
    assert not hasattr(attachment_routes, "RequestTooLarge")


# --- proxy headers and the rate limit ---------------------------------------------------------------


def _stack(monkeypatch, allowed):
    """The same stack uvicorn builds: ProxyHeadersMiddleware around the rate limit."""
    import uvicorn

    from personal_brain.cli import proxy_options

    environ = {"FORWARDED_ALLOW_IPS": allowed} if allowed else {}
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    config = uvicorn.Config(RateLimitMiddleware(app, max_requests=2), **proxy_options(environ))
    config.load()
    return TestClient(config.loaded_app)  # the client host of TestClient is "testclient"


def test_with_forwarded_allow_ips_each_forwarded_client_has_its_own_bucket(monkeypatch):
    http = _stack(monkeypatch, "testclient")
    first = {"X-Forwarded-For": "203.0.113.10"}
    second = {"X-Forwarded-For": "203.0.113.20"}
    assert [http.get("/upload/t", headers=first).status_code for _ in range(3)] == [200, 200, 429]
    assert http.get("/upload/t", headers=second).status_code == 200  # not blocked by the first


def test_without_forwarded_allow_ips_the_header_is_ignored(monkeypatch):
    http = _stack(monkeypatch, None)
    codes = [
        http.get("/upload/t", headers={"X-Forwarded-For": f"203.0.113.{n}"}).status_code for n in range(3)
    ]
    assert codes == [200, 200, 429]  # one bucket for the proxy address


def test_a_proxy_not_in_the_list_is_not_trusted(monkeypatch):
    http = _stack(monkeypatch, "192.0.2.1")
    codes = [
        http.get("/upload/t", headers={"X-Forwarded-For": f"203.0.113.{n}"}).status_code for n in range(3)
    ]
    assert codes == [200, 200, 429]


@pytest.mark.parametrize("value", ["*", "10.0.0.2,*", " * "])
def test_forwarded_allow_ips_never_accepts_a_wildcard(value):
    from personal_brain.cli import proxy_options

    with pytest.raises(ValueError):
        proxy_options({"FORWARDED_ALLOW_IPS": value})


def test_proxy_options_pass_the_value_to_uvicorn():
    from personal_brain.cli import proxy_options

    assert proxy_options({}) == {}
    assert proxy_options({"FORWARDED_ALLOW_IPS": "  "}) == {}
    assert proxy_options({"FORWARDED_ALLOW_IPS": "10.0.0.2"}) == {
        "proxy_headers": True,
        "forwarded_allow_ips": "10.0.0.2",
    }


def test_serve_refuses_a_wildcard_before_starting(tmp_path, monkeypatch, capsys):
    from personal_brain.cli import main

    root, _repo = make_repo(tmp_path)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    for name, value in {
        "GITHUB_CLIENT_ID": "fictional-id",
        "GITHUB_CLIENT_SECRET": "fictional-secret",
        "ALLOWED_GITHUB_USER_ID": "1",
        "TOKEN_PEPPER": PEPPER,
    }.items():
        monkeypatch.setenv(name, value)
    code = main([
        "serve", "--db", str(tmp_path / "x.db"), "--records", str(root), "--transport", "http",
        "--auth", "--public-url", PUBLIC_URL, "--auth-db", str(tmp_path / "auth.db"),
    ])
    assert code == 1
    assert "never '*'" in capsys.readouterr().err
