"""Shared fixtures for the write and attachment tests. Fictional data only."""

from __future__ import annotations

import shutil
from pathlib import Path

from personal_brain.gitrepo import GitRepo
from personal_brain.refresh import IndexRefresher
from personal_brain.writes import Writer

EXAMPLES = Path(__file__).resolve().parent.parent / "examples" / "records"
PEPPER = "test-pepper-value-not-used-in-production-xx"


def make_repo(tmp_path: Path) -> tuple[Path, GitRepo]:
    root = tmp_path / "records"
    shutil.copytree(EXAMPLES, root)
    repo = GitRepo(root)
    repo.run("init", "--quiet")
    repo.run("add", "--all")
    repo.run("commit", "--quiet", "--no-verify", "-m", "fictional records")
    return root, repo


def make_writer(tmp_path: Path, uploads=None) -> tuple[Writer, Path, GitRepo, Path]:
    root, repo = make_repo(tmp_path)
    db = tmp_path / "index.db"
    refresher = IndexRefresher(root, db, repo)
    refresher.rebuild()
    return Writer(root, refresher, repo=repo, uploads=uploads), root, repo, db


def entry(**overrides) -> dict:
    fields = {
        "domain": "health",
        "event_type": "prescription",
        "date": "2026-07-14",
        "title": "Prescription: fictional saline spray",
        "body": "Fictional doctor prescribed saline spray twice a day.",
        "source": "fictional photo of prescription",
    }
    fields.update(overrides)
    return fields


def commit_count(repo: GitRepo) -> int:
    return int(repo.run("rev-list", "--count", "HEAD"))

PUBLIC_URL = "https://brain.example.invalid"
ALLOWED_ID = 10000001


def auth_config(tmp_path: Path):
    from personal_brain.auth.config import load_auth_config

    env = {
        "GITHUB_CLIENT_ID": "ov_example_client_id",
        "GITHUB_CLIENT_SECRET": "example-github-secret",
        "ALLOWED_GITHUB_USER_ID": str(ALLOWED_ID),
        "TOKEN_PEPPER": PEPPER,
    }
    return load_auth_config(public_url=PUBLIC_URL, auth_db=tmp_path / "auth.db", env=env)


def auth_server(tmp_path: Path, domains=None, uploads=None):
    """Public-mode server with a writer, as `serve --auth --writable` builds it."""
    from personal_brain.auth.app import build_authenticated_server
    from personal_brain.auth.github import FakeGitHubIdentity

    writer, root, repo, db = make_writer(tmp_path, uploads=uploads)
    server, _provider = build_authenticated_server(
        db,
        auth_config(tmp_path),
        domains,
        github=FakeGitHubIdentity(ALLOWED_ID),
        refresher=writer.refresher,
        writer=writer,
        uploads=uploads,
    )
    return server, writer, root, repo, db
