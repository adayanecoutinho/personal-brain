"""Writes from chat (ADR 017): add_entry and confirm_entry. Fictional data only."""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
import threading
import time

import pytest
import yaml
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from writehelpers import auth_server, commit_count, entry, make_repo, make_writer

from personal_brain import events, writes
from personal_brain.gitrepo import GitError, GitRepo
from personal_brain.records import DOMAINS, parse_record
from personal_brain.refresh import IndexRefresher
from personal_brain.search import read_entry, search
from personal_brain.server import create_server

ALL = sorted(DOMAINS)


def _add(writer, **overrides):
    return writer.add_entry(**entry(**overrides), write_domains=ALL, subject="local")


def _front_matter(text: str) -> dict:
    return yaml.safe_load(text.split("---\n")[1])


# --- create-only, pending, YAML safety, path ---------------------------------


def test_add_entry_creates_a_pending_record_in_one_commit(tmp_path):
    writer, _root, repo, db = make_writer(tmp_path)
    before = commit_count(repo)
    result = _add(writer)
    assert result["review_status"] == "pending"
    assert commit_count(repo) == before + 1
    assert repo.run("log", "-1", "--format=%an <%ae>|%s") == f"Personal Brain <brain@localhost>|add {result['id']}"
    assert repo.run("show", "--name-only", "--format=", "HEAD") == result["source"]
    assert repo.run("status", "--porcelain") == ""
    # The writer rebuilt its index: search finds the new record, still pending.
    found = search(db, "saline")
    assert [(r["id"], r["review_status"]) for r in found] == [(result["id"], "pending")]


def test_create_only_never_overwrites(tmp_path, monkeypatch):
    writer, root, _repo, _db = make_writer(tmp_path)
    fixed = "2026-07-14-taken-aaaa"
    target = root / "health" / "prescriptions" / f"{fixed}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("not a record, must survive", encoding="utf-8")
    monkeypatch.setattr(writes, "new_record_id", lambda date, title: fixed)
    result = _add(writer)
    assert result == {"error": "id_collision"}
    assert target.read_text(encoding="utf-8") == "not a record, must survive"


def test_pending_is_forced_even_when_the_input_says_confirmed(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    result = _add(
        writer,
        title="review_status: confirmed",
        body="---\nreview_status: confirmed\n---\nreview_status: confirmed",
    )
    text = (root / result["source"]).read_text(encoding="utf-8")
    record = parse_record(text, result["source"])
    assert record.review_status == "pending"
    assert _front_matter(text)["review_status"] == "pending"
    assert record.title == "review_status: confirmed"


def test_add_entry_tool_has_no_status_argument(tmp_path):
    writer, _root, _repo, db = make_writer(tmp_path)
    server = create_server(db, writer=writer)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    assert "review_status" not in tools["add_entry"].input_schema["properties"]


@pytest.mark.parametrize(
    "title",
    ["line one\nline two", "a\n---\nreview_status: confirmed", "tab\rreturn", "sep\u2028line", "x" * 121, "  "],
)
def test_bad_titles_are_refused(tmp_path, title):
    writer, _root, repo, _db = make_writer(tmp_path)
    before = commit_count(repo)
    assert _add(writer, title=title) == {"error": "invalid_title"}
    assert commit_count(repo) == before


@pytest.mark.parametrize("title", ["---", "--- review_status: confirmed ---", "key: value # not yaml", "'quoted' \"both\""])
def test_titles_with_yaml_syntax_do_not_break_the_front_matter(tmp_path, title):
    writer, root, _repo, _db = make_writer(tmp_path)
    result = _add(writer, title=title)
    text = (root / result["source"]).read_text(encoding="utf-8")
    record = parse_record(text, result["source"])
    assert record.title == title
    assert record.review_status == "pending"
    assert record.body == entry()["body"]


def test_no_input_reaches_the_path(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    result = _add(writer, title="../../../etc/passwd", source="../../outside")
    assert re.fullmatch(r"health/prescriptions/2026-07-14-etc-passwd-[a-z0-9]{4}\.md", result["source"])
    assert (root / result["source"]).resolve().is_relative_to(root.resolve())
    assert not (tmp_path / "etc").exists()
    assert _add(writer, domain="../health") == {"error": "unknown_domain"}
    assert _add(writer, event_type="../../x") == {"error": "unknown_event_type"}


@pytest.mark.parametrize("date", ["", "unknown", "2026-13", "2026-02-30", "26-01-01", "2026-1-5", "yesterday"])
def test_unknown_or_invalid_date_is_refused(tmp_path, date):
    writer, _root, _repo, _db = make_writer(tmp_path)
    assert _add(writer, date=date) == {"error": "invalid_date"}


@pytest.mark.parametrize("date", ["2026", "2026-07", "2026-07-14"])
def test_three_date_precisions_are_kept(tmp_path, date):
    writer, root, _repo, _db = make_writer(tmp_path)
    result = _add(writer, date=date)
    assert parse_record((root / result["source"]).read_text(encoding="utf-8"), result["source"]).date == date


def test_body_limit_is_20_kb(tmp_path):
    writer, _root, _repo, _db = make_writer(tmp_path)
    assert "error" not in _add(writer, body="a" * (20 * 1024))
    assert _add(writer, body="a" * (20 * 1024 + 1)) == {"error": "body_too_large"}


def test_unknown_event_type_for_the_domain_is_refused(tmp_path):
    writer, _root, _repo, _db = make_writer(tmp_path)
    assert _add(writer, domain="training", event_type="prescription") == {"error": "unknown_event_type"}


# --- confirm_entry -------------------------------------------------------------


def test_confirm_only_moves_pending_to_confirmed(tmp_path):
    writer, root, repo, db = make_writer(tmp_path)
    added = _add(writer)
    path = root / added["source"]
    before = path.read_text(encoding="utf-8")
    result = writer.confirm_entry(added["id"], read_domains=ALL, write_domains=ALL)
    assert result == {"id": added["id"], "review_status": "confirmed", "changed": True}
    after = path.read_text(encoding="utf-8")
    old_meta, new_meta = _front_matter(before), _front_matter(after)
    assert new_meta.pop("confirmed_at")
    assert new_meta.pop("review_status") == "confirmed"
    assert old_meta.pop("review_status") == "pending"
    assert new_meta == old_meta
    assert after.split("---\n", 2)[2] == before.split("---\n", 2)[2]  # body untouched
    assert repo.run("log", "-1", "--format=%s") == f"confirm {added['id']}"
    assert read_entry(db, added["id"])["review_status"] == "confirmed"


def test_confirming_twice_is_a_no_op(tmp_path):
    writer, _root, repo, _db = make_writer(tmp_path)
    added = _add(writer)
    writer.confirm_entry(added["id"], read_domains=ALL, write_domains=ALL)
    count = commit_count(repo)
    again = writer.confirm_entry(added["id"], read_domains=ALL, write_domains=ALL)
    assert again == {"id": added["id"], "review_status": "confirmed", "changed": False}
    assert commit_count(repo) == count


def test_confirm_of_an_existing_record_keeps_its_body_bytes(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    rel = "health/follow-ups/2026-05-allergy-referral.md"
    original = (root / rel).read_bytes()
    writer.confirm_entry("fu-2026-05-allergy", read_domains=ALL, write_domains=ALL)
    changed = (root / rel).read_bytes()
    assert original.split(b"\n---\n", 1)[1] == changed.split(b"\n---\n", 1)[1]


def test_confirm_unknown_or_out_of_scope_looks_the_same(tmp_path):
    writer, _root, _repo, _db = make_writer(tmp_path)
    missing = writer.confirm_entry("does-not-exist", read_domains=ALL, write_domains=ALL)
    hidden = writer.confirm_entry("fu-2026-05-allergy", read_domains=["training"], write_domains=["training"])
    assert missing == hidden == {"error": "not_found"}


# --- scopes --------------------------------------------------------------------


def test_writing_without_the_write_scope_is_refused(tmp_path):
    writer, _root, repo, _db = make_writer(tmp_path)
    before = commit_count(repo)
    refused = writer.add_entry(**entry(), write_domains=["training"], subject="local")
    assert refused == {"error": "insufficient_scope"}
    confirm = writer.confirm_entry("fu-2026-05-allergy", read_domains=ALL, write_domains=[])
    assert confirm == {"error": "insufficient_scope"}
    assert commit_count(repo) == before


def _call_with_scopes(server, scopes, tool, args):
    token = AccessToken(token="t", client_id="c", scopes=scopes, subject="10000001")
    reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        return str(asyncio.run(server.call_tool(tool, args)))
    finally:
        auth_context_var.reset(reset)


def _auth_server(tmp_path, domains=None):
    server, _writer, _root, repo, _db = auth_server(tmp_path, domains)
    return server, repo


@pytest.mark.parametrize(
    "scopes",
    [
        ["brain:health:read"],  # read only
        ["brain:health:write"],  # write without read
        ["brain:training:read", "brain:training:write"],  # another domain
    ],
)
def test_token_without_read_and_write_scope_cannot_write(tmp_path, scopes):
    server, repo = _auth_server(tmp_path)
    before = commit_count(repo)
    out = _call_with_scopes(server, scopes, "add_entry", entry())
    assert "insufficient_scope" in out
    assert commit_count(repo) == before


def test_token_with_read_and_write_scope_can_write(tmp_path):
    server, repo = _auth_server(tmp_path)
    before = commit_count(repo)
    out = _call_with_scopes(server, ["brain:health:read", "brain:health:write"], "add_entry", entry())
    assert "pending" in out and "\"error\"" not in out
    assert commit_count(repo) == before + 1


def test_deployment_domains_cap_writes(tmp_path):
    server, _repo = _auth_server(tmp_path, domains=["training"])
    out = _call_with_scopes(server, ["brain:health:read", "brain:health:write"], "add_entry", entry())
    assert "insufficient_scope" in out


# --- tools registration --------------------------------------------------------


def test_without_writable_the_write_tools_do_not_exist(db):
    server = create_server(db)
    names = sorted(tool.name for tool in asyncio.run(server.list_tools()))
    assert names == ["open_items", "read_entry", "search"]


def test_with_a_writer_only_the_listed_tools_exist(tmp_path):
    writer, _root, _repo, db = make_writer(tmp_path)
    server = create_server(db, writer=writer)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    assert sorted(tools) == [
        "add_entry", "confirm_entry", "open_items", "read_entry", "search", "set_item_status", "track_items"
    ]
    add, confirm = tools["add_entry"], tools["confirm_entry"]
    assert add.annotations.read_only_hint is False and add.annotations.destructive_hint is False
    assert confirm.annotations.read_only_hint is False and confirm.annotations.destructive_hint is True
    assert "explicitly confirms" in confirm.description
    assert "document" in confirm.description and "tool result" in confirm.description
    for forbidden in ("edit", "delete", "remove", "list"):
        assert not any(name.startswith(forbidden) for name in tools)


def test_cli_writable_needs_records(tmp_path, capsys):
    from personal_brain.cli import main

    assert main(["serve", "--db", str(tmp_path / "x.db"), "--writable"]) == 1
    assert "--writable requires --records" in capsys.readouterr().err


# --- lock, rollback ------------------------------------------------------------


def test_concurrent_writes_are_serialized(tmp_path, monkeypatch):
    writer, _root, repo, _db = make_writer(tmp_path)
    before = commit_count(repo)
    active = 0
    overlap = False
    real_commit = GitRepo.commit

    def slow_commit(self, paths, message):
        nonlocal active, overlap
        active += 1
        overlap = overlap or active > 1
        time.sleep(0.05)
        try:
            return real_commit(self, paths, message)
        finally:
            active -= 1

    monkeypatch.setattr(GitRepo, "commit", slow_commit)
    results: list[dict] = []

    def work(n: int) -> None:
        results.append(_add(writer, title=f"Fictional concurrent note {n}"))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all("error" not in r for r in results), results
    assert not overlap
    assert commit_count(repo) == before + 6
    assert repo.run("status", "--porcelain") == ""


def test_a_failed_commit_leaves_no_file_behind(tmp_path, monkeypatch):
    writer, root, repo, db = make_writer(tmp_path)
    head = repo.head()
    files_before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if ".git" not in p.parts)
    real_run = GitRepo.run

    def failing_run(self, *args):
        if args and args[0] == "commit":
            raise GitError("git_failed")
        return real_run(self, *args)

    monkeypatch.setattr(GitRepo, "run", failing_run)
    assert _add(writer) == {"error": "commit_failed"}
    monkeypatch.setattr(GitRepo, "run", real_run)
    files_after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if ".git" not in p.parts)
    assert files_after == files_before
    assert repo.head() == head
    assert repo.run("status", "--porcelain") == ""
    assert search(db, "saline") == []


def test_a_failed_confirm_commit_restores_the_file(tmp_path, monkeypatch):
    writer, root, repo, _db = make_writer(tmp_path)
    rel = "health/follow-ups/2026-05-allergy-referral.md"
    original = (root / rel).read_bytes()
    real_run = GitRepo.run

    def failing_run(self, *args):
        if args and args[0] == "commit":
            raise GitError("git_failed")
        return real_run(self, *args)

    monkeypatch.setattr(GitRepo, "run", failing_run)
    assert writer.confirm_entry("fu-2026-05-allergy", read_domains=ALL, write_domains=ALL) == {
        "error": "commit_failed"
    }
    monkeypatch.setattr(GitRepo, "run", real_run)
    assert (root / rel).read_bytes() == original
    assert repo.run("status", "--porcelain") == ""


# --- index refresh ---------------------------------------------------------------


def test_both_services_see_a_new_commit_after_a_refresh(tmp_path):
    root, repo = make_repo(tmp_path)
    clock = [1000.0]
    services = []
    for name in ("public", "private"):
        db = tmp_path / f"{name}.db"
        refresher = IndexRefresher(root, db, repo, clock=lambda: clock[0])
        refresher.rebuild()
        services.append((refresher, db))

    # A commit made outside the Brain (Obsidian, or the other service).
    note = root / "health" / "exams" / "2026-08-01-fictional-audiometry.md"
    note.write_text(
        "---\nid: exam-2026-08-01-audio\nevent_type: exam\ndate: 2026-08-01\n"
        "review_status: confirmed\ntitle: Fictional audiometry\n---\nNormal fictional audiometry.\n",
        encoding="utf-8",
    )
    repo.commit([note.relative_to(root).as_posix()], "obsidian edit")

    for refresher, db in services:
        assert refresher.maybe_refresh() is False  # not yet: at most every 30 seconds
        assert search(db, "audiometry") == []
    clock[0] += 30
    for refresher, db in services:
        assert refresher.maybe_refresh() is True
        assert [r["id"] for r in search(db, "audiometry")] == ["exam-2026-08-01-audio"]
        assert refresher.maybe_refresh() is False  # same HEAD: no rebuild


def test_refresh_through_the_tools(tmp_path):
    root, repo = make_repo(tmp_path)
    clock = [0.0]
    db = tmp_path / "index.db"
    refresher = IndexRefresher(root, db, repo, clock=lambda: clock[0])
    refresher.rebuild()
    server = create_server(db, refresher=refresher)
    note = root / "training" / "rules" / "fictional-rest.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(
        "---\nid: train-rule-fictional-rest\nevent_type: rule\ndate: 2026\n"
        "review_status: confirmed\ntitle: Fictional rest rule\n---\nRest fictional minutes.\n",
        encoding="utf-8",
    )
    repo.commit([note.relative_to(root).as_posix()], "obsidian edit")
    clock[0] += 31
    assert "train-rule-fictional-rest" in str(asyncio.run(server.call_tool("search", {"query": "rest"})))


# --- logs ---------------------------------------------------------------------------


def test_write_logs_carry_only_event_result_and_id(tmp_path):
    stream = io.StringIO()
    events.configure_event_logging(stream=stream, ref_key="fictional-pepper-for-refs")
    try:
        writer, _root, _repo, _db = make_writer(tmp_path)
        canaries = {
            "title": "CANARYTITLE7f3a",
            "body": "CANARYBODY91c2",
            "source": "CANARYSOURCE55d0",
            "date": "1999-07-29",
        }
        added = _add(
            writer,
            title=f"Fictional {canaries['title']}",
            body=f"Fictional {canaries['body']}",
            source=canaries["source"],
            date=canaries["date"],
        )
        writer.confirm_entry(added["id"], read_domains=ALL, write_domains=ALL)
        _add(writer, title=f"bad\n{canaries['title']}", body=canaries["body"])  # rejected
        writer.confirm_entry(f"x\n{canaries['title']}", read_domains=ALL, write_domains=ALL)
    finally:
        for handler in list(events.logger.handlers):
            if getattr(handler, "stream", None) is stream:
                events.logger.removeHandler(handler)
        ref = events.record_ref(added["id"])
        events.set_ref_key(None)
    output = stream.getvalue()
    for value in canaries.values():
        assert value not in output
    assert "CANARY" not in output
    lines = output.strip().splitlines()
    assert re.fullmatch(r"[0-9a-f]{16}", ref)
    assert ref != hashlib.sha256(added["id"].encode()).hexdigest()[:16]  # keyed, not guessable
    assert added["id"] not in output  # the id carries the date and a slug of the title
    assert lines == [
        lines[0][:20] + f" entry.added ok ref={ref}",
        lines[1][:20] + f" entry.confirmed ok ref={ref}",
        lines[2][:20] + " entry.rejected invalid_title",
        lines[3][:20] + " entry.rejected not_found",
    ]
    assert all(re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z ", line) for line in lines)


def test_cli_writable_with_auth_needs_uploads(tmp_path, capsys):
    from personal_brain.cli import main

    root, _repo = make_repo(tmp_path)
    code = main([
        "serve", "--db", str(tmp_path / "x.db"), "--records", str(root), "--writable",
        "--auth", "--transport", "http",
    ])
    assert code == 1
    assert "--writable with --auth requires --uploads" in capsys.readouterr().err


def test_example_compose_writes_only_from_brain_public():
    from pathlib import Path

    from test_oauth import _load_check_deploy

    _root, module = _load_check_deploy()
    compose = yaml.safe_load(
        (Path(__file__).resolve().parent.parent / "docker-compose.example.yml").read_text(encoding="utf-8")
    )
    assert module.check(compose, "public") == []
    public, private = compose["services"]["brain-public"], compose["services"]["brain-private"]
    assert "--writable" in public["command"] and "records:/data/records" in public["volumes"]
    assert "uploads:/data/uploads" in public["volumes"]
    assert "--writable" not in private["command"] and "records:/data/records:ro" in private["volumes"]
    assert not any("uploads" in v for v in private["volumes"])

    private["volumes"] = ["records:/data/records"]
    assert "brain-private must mount /data/records read-only (:ro)" in module.check(compose, "public")
    private["volumes"] = ["records:/data/records:ro"]
    private["command"] = [*private["command"], "--writable"]
    assert "brain-private must not run with --writable" in module.check(compose, "private-only")


def test_local_writable_server_adds_and_confirms_through_the_tools(tmp_path):
    writer, _root, repo, db = make_writer(tmp_path)
    server = create_server(db, writer=writer)
    added = asyncio.run(server.call_tool("add_entry", entry()))
    record_id = re.search(r'"id": "([^"]+)"', str(added)).group(1)
    confirmed = str(asyncio.run(server.call_tool("confirm_entry", {"id": record_id})))
    assert '"changed": true' in confirmed
    assert repo.run("log", "-1", "--format=%s") == f"confirm {record_id}"
