"""The migration keeps every byte it does not add (PR for the CRLF finding). Fictional data only."""

from __future__ import annotations

import pytest
from writehelpers import commit_count, entry, make_repo, make_writer

from personal_brain import migrate
from personal_brain.migrate import plan_migration, run_migration
from personal_brain.records import DOMAINS, RecordError

PDF = b"%PDF-1.4\n% fictional original\n%%EOF\n"
REL = "health/encounters/2026-01-20-gastroenterology.md"
LINK = b"![[../attachments/scan-a.pdf]]"
ALL = sorted(DOMAINS)


def _vault(tmp_path, *, crlf: bool, final_newline: bool = True):
    root, repo = make_repo(tmp_path)
    folder = root / "health" / "attachments"
    folder.mkdir()
    (folder / "scan-a.pdf").write_bytes(PDF)
    data = (root / REL).read_bytes().replace(b"\r\n", b"\n").rstrip(b"\n")
    data += b"\n\n" + LINK + (b"\n" if final_newline else b"")
    if crlf:
        data = data.replace(b"\n", b"\r\n")
    (root / REL).write_bytes(data)
    repo.commit([REL, "health/attachments"], "fictional vault")
    return root, repo, data


def _numstat(repo) -> tuple[int, int]:
    added, deleted, _name = repo.run("show", "--numstat", "--format=", "HEAD").split("\t")
    return int(added), int(deleted)


def test_a_crlf_record_keeps_crlf_and_only_gains_lines(tmp_path):
    root, repo, old = _vault(tmp_path, crlf=True)
    assert run_migration(root)["records_changed"] == 1
    new = (root / REL).read_bytes()
    assert _numstat(repo) == (2, 0)  # `attachments:` and one item, no line removed or edited
    assert new.replace(b"\r\n", b"").count(b"\n") == 0 and new.count(b"\r\n") == old.count(b"\r\n") + 2
    assert b"attachments:\r\n- scan-a.pdf\r\n---\r\n" in new
    kept = [line for line in new.splitlines(keepends=True) if line not in (b"attachments:\r\n", b"- scan-a.pdf\r\n")]
    assert b"".join(kept) == old  # remove the two new lines and the original is back, byte for byte


def test_an_lf_record_keeps_lf_and_only_gains_lines(tmp_path):
    root, repo, old = _vault(tmp_path, crlf=False)
    run_migration(root)
    new = (root / REL).read_bytes()
    assert _numstat(repo) == (2, 0)
    assert b"\r" not in new
    kept = [line for line in new.splitlines(keepends=True) if line not in (b"attachments:\n", b"- scan-a.pdf\n")]
    assert b"".join(kept) == old


@pytest.mark.parametrize("crlf", [False, True])
def test_a_record_without_a_final_newline_keeps_its_last_line(tmp_path, crlf):
    root, repo, old = _vault(tmp_path, crlf=crlf, final_newline=False)
    run_migration(root)
    new = (root / REL).read_bytes()
    assert not new.endswith(b"\n") and new.endswith(LINK)
    assert _numstat(repo) == (2, 0)
    assert new.endswith(old[-200:])  # the body is untouched, down to the last byte


def test_a_second_run_changes_nothing(tmp_path):
    root, repo, _old = _vault(tmp_path, crlf=True)
    run_migration(root)
    head, data, commits = repo.head(), (root / REL).read_bytes(), commit_count(repo)
    assert plan_migration(root).counts()["records_changed"] == 0
    assert run_migration(root)["records_changed"] == 0
    assert (repo.head(), (root / REL).read_bytes(), commit_count(repo)) == (head, data, commits)


def test_a_plan_that_rewrites_a_line_is_refused_and_nothing_is_written(tmp_path, monkeypatch):
    root, repo, old = _vault(tmp_path, crlf=True)
    head = repo.head()
    real = migrate.plan_migration

    def lf_plan(path):  # what the first real run did: the text came back with LF
        plan = real(path)
        plan.changes = {rel: text.replace("\r\n", "\n") for rel, text in plan.changes.items()}
        return plan

    monkeypatch.setattr(migrate, "plan_migration", lf_plan)
    with pytest.raises(RecordError) as caught:
        run_migration(root)
    assert caught.value.code == "migration_mismatch"
    assert (root / REL).read_bytes() == old
    assert repo.head() == head and repo.run("status", "--porcelain") == ""


def test_confirm_entry_keeps_crlf(tmp_path):
    """The other path that rewrites an existing record (ADR 017) also keeps the file's own ending."""
    writer, root, repo, _db = make_writer(tmp_path)
    added = writer.add_entry(**entry(), write_domains=ALL, subject="local")
    path = root / added["source"]
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    repo.commit([added["source"]], "fictional CRLF record")
    old = path.read_bytes()
    assert writer.confirm_entry(added["id"], read_domains=ALL, write_domains=ALL)["changed"] is True
    new = path.read_bytes()
    assert new.replace(b"\r\n", b"").count(b"\n") == 0
    assert new.count(b"\r\n") == old.count(b"\r\n") + 1  # only `confirmed_at` is new
    assert new.endswith(old.split(b"---\r\n", 2)[2])  # body untouched
