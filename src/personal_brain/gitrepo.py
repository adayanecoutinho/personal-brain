"""The data repository seen through the `git` CLI (docs/adr/017-writes-from-chat.md, section 4).

`git` is called with fixed arguments and no shell. Global and system configuration
and hooks are ignored, so the result does not depend on the host. Writers are
serialized by a lock file next to the repository's own metadata.
"""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

AUTHOR_NAME = "Personal Brain"
AUTHOR_EMAIL = "brain@localhost"
LOCK_NAME = "personal-brain-write.lock"
GIT_TIMEOUT_SECONDS = 30

_process_lock = threading.Lock()


class GitError(RuntimeError):
    """A git command failed. Its output is not kept: it can name files.

    `code` is safe to return and to log: `git_failed`, `git_unavailable` or
    `repo_locked` (a leftover `index.lock`, which is never deleted here).
    """

    def __init__(self, code: str = "git_failed"):
        super().__init__(code)
        self.code = code


class GitRepo:
    def __init__(self, root: Path, *, executable: str = "git") -> None:
        self.root = Path(root)
        self.executable = executable

    def _env(self) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": AUTHOR_NAME,
            "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
            "GIT_COMMITTER_NAME": AUTHOR_NAME,
            "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL,
        }

    def run(self, *args: str) -> str:
        command = [
            self.executable,
            "-C",
            str(self.root),
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            *args,
        ]
        try:
            done = subprocess.run(
                command,
                shell=False,
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_SECONDS,
                env=self._env(),
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitError("git_unavailable") from exc
        if done.returncode != 0:
            raise GitError("git_failed")
        return done.stdout.strip()

    def head(self) -> str | None:
        """The commit HEAD points to, or None (not a repository, no commit, no git)."""
        try:
            return self.run("rev-parse", "--verify", "--quiet", "HEAD") or None
        except GitError:
            return None

    def git_dir(self) -> Path:
        return Path(self.run("rev-parse", "--absolute-git-dir"))

    def commit(self, paths: list[str], message: str) -> str:
        """Commit exactly `paths` (relative to the root). Returns the new HEAD.

        If git reports an error but HEAD did move to a commit with exactly these
        paths and this message, the commit landed: it is treated as a success, so
        the caller does not undo a change that is already in the history.
        """
        index_lock = self.git_dir() / "index.lock"
        if index_lock.exists():
            raise GitError("repo_locked")
        before = self.head()
        try:
            self.run("add", "--", *paths)
            self.run("commit", "--no-verify", "--quiet", "-m", message, "--", *paths)
        except GitError:
            if self._landed(before, paths, message):
                return self.head() or ""
            if index_lock.exists():
                raise GitError("repo_locked") from None
            raise
        head = self.head()
        if head is None or head == before:
            raise GitError("git_failed")
        return head

    def _landed(self, before: str | None, paths: list[str], message: str) -> bool:
        head = self.head()
        if head is None or head == before:
            return False
        try:
            parent = self.run("rev-parse", "--verify", "--quiet", f"{head}^") if before else ""
            changed = self.run("show", "--name-only", "--format=", head).splitlines()
            subject = self.run("log", "-1", "--format=%s", head)
        except GitError:
            return False
        return (parent or None) == before and sorted(changed) == sorted(paths) and subject == message

    def unstage(self, paths: list[str]) -> None:
        """Best effort: take `paths` out of the index after a failed commit."""
        try:
            if self.head() is None:
                self.run("rm", "--cached", "--quiet", "--ignore-unmatch", "--", *paths)
            else:
                self.run("reset", "--quiet", "--", *paths)
        except GitError:
            pass

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        """Serialize writers: one thread at a time here, one process at a time on disk."""
        with _process_lock:
            path = self.git_dir() / LOCK_NAME
            with open(path, "a+b") as handle:
                _lock_file(handle)
                try:
                    yield
                finally:
                    _unlock_file(handle)


try:  # POSIX (the container)
    import fcntl

    def _lock_file(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

    def _unlock_file(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

except ImportError:  # pragma: no cover - Windows development machines
    import msvcrt

    def _lock_file(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)

    def _unlock_file(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
