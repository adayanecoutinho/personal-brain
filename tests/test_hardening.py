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
    STAGED_TTL_SECONDS,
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
    store.claim_link(token)
    store.incoming_path(upload_id).write_bytes(PDF)
    store.stage(upload_id, "application/pdf")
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
    wall.now += STAGED_TTL_SECONDS + 1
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

    args = argparse.Namespace(auth_command="revoke-all", auth_db=tmp_path / "auth.db", uploads=tmp_path / "uploads")
    assert run_auth_command(args, {"TOKEN_PEPPER": PEPPER}) == 0

    assert http.get(open_link["url"].removeprefix(PUBLIC_URL)).status_code == 410
    assert _upload(http, open_link["url"]).status_code == 410
    assert http.get(download["url"].removeprefix(PUBLIC_URL)).status_code == 404
    assert _call(server, "add_entry", {**entry(), "attachments": [staged_link["upload_id"]]}) == {
        "error": "upload_not_received"
    }
    assert not list((tmp_path / "uploads" / "staging").iterdir())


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
