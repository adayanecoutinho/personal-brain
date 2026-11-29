"""A link burns only when the file arrives whole, and a refused upload says why. Fictional data only."""

from __future__ import annotations

import asyncio
import re
import threading

import pytest
from test_attachments import PDF, _call, _setup, _upload
from test_hardening import (
    BOUNDARY,
    CLOSING,
    FILE_HEAD,
    MULTIPART,
    _asgi_scope,
    _incoming,
)
from writehelpers import PEPPER, PUBLIC_URL, entry

from personal_brain import events
from personal_brain.auth.app import wrap_app
from personal_brain.uploads import (
    MAX_ATTEMPTS,
    RECEIVING_STALE_SECONDS,
    UPLOAD_EXPIRED,
    UPLOAD_IN_PROGRESS,
    Attempt,
    UploadStore,
)

REASONS = sorted(events.REJECT_REASONS)
LINE = re.compile(r"^attachment\.rejected upload_not_received reason=(" + "|".join(REASONS) + ")$")
NOTE_ONLY = f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="note"\r\n\r\nhello\r\n--{BOUNDARY}--\r\n'.encode()
TWO_FILES = FILE_HEAD + PDF + f'\r\n--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="b.pdf"\r\n\r\n'.encode() + PDF + CLOSING


def _link(tmp_path):
    server, http, _writer, _root, _repo, _db, store, clock = _setup(tmp_path)
    link = _call(server, "create_upload_link", {"domain": "health"})
    return server, http, store, clock, link["url"].removeprefix(PUBLIC_URL), link["upload_id"]


def _reasons(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "personal_brain.events"]


def _drive(server, path, chunks, ending):
    """Run the ASGI app with a body that stops: 'disconnect' or 'cancel'. Returns the status or None."""
    app = wrap_app(server.streamable_http_app(), PEPPER)
    sent: list[dict] = []

    async def scenario():
        queue = list(chunks)
        hang = asyncio.Event()

        async def receive():
            if queue:
                return {"type": "http.request", "body": queue.pop(0), "more_body": True}
            if ending == "disconnect":
                return {"type": "http.disconnect"}
            await hang.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        task = asyncio.ensure_future(app(_asgi_scope(path), receive, send))
        if ending == "cancel":
            await asyncio.sleep(0.2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task

    asyncio.run(scenario())
    return next((m["status"] for m in sent if m["type"] == "http.response.start"), None)


# --- (a) a fixed reason in the log ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "headers", "reason"),
    [
        (b"x", {"content-type": "text/plain"}, "no_boundary"),
        (NOTE_ONLY, MULTIPART, "no_file_part"),
        (TWO_FILES, MULTIPART, "no_file_part"),
        (FILE_HEAD + CLOSING, MULTIPART, "empty_file"),
        (FILE_HEAD + PDF, MULTIPART, "truncated_body"),
        (b"", MULTIPART, "truncated_body"),
    ],
    ids=["no-boundary", "note-only", "two-files", "empty-file", "cut-body", "empty-body"],
)
def test_each_refusal_logs_one_fixed_reason(tmp_path, caplog, body, headers, reason):
    _server, http, _store, _clock, path, _id = _link(tmp_path)
    caplog.set_level("INFO", logger="personal_brain.events")
    response = http.post(path, content=body, headers=headers)
    assert response.status_code == 400
    assert _reasons(caplog) == [f"attachment.rejected upload_not_received reason={reason}"]
    assert _incoming(tmp_path) == []


def test_a_disconnect_and_a_cancel_log_client_disconnected(tmp_path, caplog):
    for ending in ("disconnect", "cancel"):
        server, _http, store, _clock, path, _id = _link(tmp_path / ending)
        caplog.clear()
        caplog.set_level("INFO", logger="personal_brain.events")
        _drive(server, path, [FILE_HEAD + PDF], ending)
        assert _reasons(caplog) == ["attachment.rejected upload_not_received reason=client_disconnected"], ending
        assert _incoming(tmp_path / ending) == []
        assert store.upload_link_error(path.rsplit("/", 1)[1]) is None  # free again, not burnt


def test_every_reason_line_has_nothing_but_the_fixed_words(tmp_path, caplog):
    _server, http, _store, _clock, path, _id = _link(tmp_path)
    caplog.set_level("INFO", logger="personal_brain.events")
    secret = "scan-of-my-results.pdf"
    body = FILE_HEAD.replace(b"a.pdf", secret.encode()) + PDF  # a name and bytes are in the request
    http.post(path, content=body, headers=MULTIPART)
    lines = _reasons(caplog)
    assert len(lines) == 1 and LINE.match(lines[0])
    assert secret not in lines[0] and "fictional" not in lines[0]


def test_a_reason_outside_the_list_never_reaches_the_log(caplog):
    caplog.set_level("INFO", logger="personal_brain.events")
    events.event(events.ATTACHMENT_REJECTED, "upload_not_received", reason="/srv/secret-name.pdf")
    events.event(events.ATTACHMENT_REJECTED, "too_large", reason="empty_file")  # a list reason on any code
    messages = _reasons(caplog)
    assert messages[0] == "attachment.rejected upload_not_received"
    assert "secret" not in "".join(messages)


# --- (b) the link burns only when the file arrives whole ------------------------------------------


def test_a_cut_body_frees_the_link_and_a_whole_upload_then_works(tmp_path):
    _server, http, store, _clock, path, upload_id = _link(tmp_path)
    cut = http.post(path, content=FILE_HEAD + PDF, headers=MULTIPART)
    assert cut.status_code == 400 and _incoming(tmp_path) == []
    assert store.upload_link_error(path.rsplit("/", 1)[1]) is None
    whole = http.post(path, content=FILE_HEAD + PDF + CLOSING, headers=MULTIPART, follow_redirects=False)
    assert whole.status_code == 303
    assert store.staged(upload_id, "health", str(10000001)).media_type == "application/pdf"
    # Now it is used: a third POST is refused and the page says the file arrived.
    assert http.post(path, content=FILE_HEAD + PDF + CLOSING, headers=MULTIPART).status_code == 410
    assert "já recebeu um arquivo" in http.get(path).text


def test_the_fourth_attempt_is_refused(tmp_path):
    _server, http, _store, _clock, path, _id = _link(tmp_path)
    for _ in range(MAX_ATTEMPTS):
        assert http.post(path, content=FILE_HEAD + PDF, headers=MULTIPART).status_code == 400
    fourth = http.post(path, content=FILE_HEAD + PDF + CLOSING, headers=MULTIPART)
    assert fourth.status_code == 410 and "expirou" in fourth.text
    assert http.get(path).status_code == 410


def test_the_ten_minute_limit_still_applies(tmp_path):
    _server, http, _store, clock, path, _id = _link(tmp_path)
    assert http.post(path, content=FILE_HEAD + PDF, headers=MULTIPART).status_code == 400
    clock.now += 11 * 60
    assert http.post(path, content=FILE_HEAD + PDF + CLOSING, headers=MULTIPART).status_code == 410


def test_two_posts_at_once_one_receives_and_the_other_gets_409(tmp_path):
    _server, http, store, _clock, path, upload_id = _link(tmp_path)
    token = path.rsplit("/", 1)[1]
    first = store.begin_upload(token)  # the first POST is still streaming
    assert first.upload_id == upload_id
    second = http.post(path, content=FILE_HEAD + PDF + CLOSING, headers=MULTIPART)
    assert second.status_code == 409
    assert "Um envio já está em andamento. Espere alguns segundos e tente de novo." in second.text
    assert store.release_link(first) is True
    assert http.post(path, content=FILE_HEAD + PDF + CLOSING, headers=MULTIPART).status_code == 200


def test_the_state_change_is_atomic_across_threads(tmp_path):
    _server, _http, store, _clock, path, _id = _link(tmp_path)
    token = path.rsplit("/", 1)[1]
    results, barrier = [], threading.Barrier(8)

    def start():
        barrier.wait()
        results.append(store.begin_upload(token))

    threads = [threading.Thread(target=start) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(1 for result in results if isinstance(result, Attempt)) == 1
    assert [result for result in results if isinstance(result, str)] == [UPLOAD_IN_PROGRESS] * 7


def test_a_stale_receiving_link_is_free_again(tmp_path):
    _server, _http, store, clock, path, upload_id = _link(tmp_path)
    token = path.rsplit("/", 1)[1]
    first = store.begin_upload(token)
    assert first.upload_id == upload_id
    clock.now += RECEIVING_STALE_SECONDS - 1
    assert store.begin_upload(token) == UPLOAD_IN_PROGRESS
    clock.now += 2
    second = store.begin_upload(token)  # the abandoned try is taken over, as attempt 2
    assert second.upload_id == upload_id and second.attempt_id != first.attempt_id


def test_a_cancelled_upload_counts_as_an_attempt_and_frees_the_link(tmp_path):
    server, http, store, _clock, path, _id = _link(tmp_path)
    _drive(server, path, [FILE_HEAD + PDF], "cancel")
    assert _incoming(tmp_path) == []
    assert http.post(path, content=FILE_HEAD + PDF + CLOSING, headers=MULTIPART).status_code == 200
    assert store.begin_upload(path.rsplit("/", 1)[1]) == UPLOAD_EXPIRED  # used now


def test_an_old_database_gets_the_new_columns(tmp_path):
    import sqlite3

    directory = tmp_path / "uploads"
    directory.mkdir()
    conn = sqlite3.connect(directory / "uploads.db")
    conn.executescript(
        """CREATE TABLE upload_links (token_digest TEXT PRIMARY KEY, upload_id TEXT NOT NULL UNIQUE,
        domain TEXT NOT NULL, subject TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        used INTEGER NOT NULL DEFAULT 0, received_at INTEGER, media_type TEXT, claimed INTEGER NOT NULL DEFAULT 0);
        INSERT INTO upload_links (token_digest, upload_id, domain, subject, created_at, expires_at)
        VALUES ('d', 'u', 'health', 's', 1800000000, 1800000600);"""
    )
    conn.commit()
    conn.close()
    store = UploadStore(directory, PEPPER, clock=lambda: 1_800_000_100.0)
    with sqlite3.connect(directory / "uploads.db") as check:
        columns = {row[1] for row in check.execute("PRAGMA table_info(upload_links)")}
        assert {"receiving_since", "attempts"} <= columns
        assert check.execute("SELECT attempts FROM upload_links").fetchone() == (0,)
    assert store.pending_count("s") == 1


def test_the_whole_upload_still_works_through_the_chat_flow(tmp_path):
    server, http, store, _clock, path, upload_id = _link(tmp_path)
    assert _upload(http, PUBLIC_URL + path, PDF).status_code == 200
    assert store.staged(upload_id, "health", str(10000001)).media_type == "application/pdf"
    added = _call(server, "add_entry", {**entry(), "attachments": [upload_id]})
    assert "id" in added and "error" not in added


# --- eighth review: an old try must not touch the new one ------------------------------------------


def _cut_body_attempt(store, token, clock):
    """An attempt that stalls: it holds the link, with a partial file."""
    attempt = store.begin_upload(token)
    store.incoming_path(attempt).write_bytes(PDF[:10])
    return attempt


def test_the_partial_files_of_two_attempts_are_never_the_same(tmp_path):
    _server, _http, store, clock, path, upload_id = _link(tmp_path)
    token = path.rsplit("/", 1)[1]
    old = _cut_body_attempt(store, token, clock)
    clock.now += RECEIVING_STALE_SECONDS + 1
    new = store.begin_upload(token)
    assert old.attempt_id != new.attempt_id
    assert store.incoming_path(old) != store.incoming_path(new)
    assert store.incoming_path(old).name == f".incoming-{upload_id}-{old.attempt_id}"
    assert store.incoming_path(new).name == f".incoming-{upload_id}-{new.attempt_id}"


def test_an_old_attempt_that_ends_after_the_new_one_took_over_changes_nothing(tmp_path):
    _server, _http, store, clock, path, upload_id = _link(tmp_path)
    token = path.rsplit("/", 1)[1]
    old = _cut_body_attempt(store, token, clock)
    clock.now += RECEIVING_STALE_SECONDS + 1
    new = store.begin_upload(token)
    store.incoming_path(new).write_bytes(PDF)
    store.incoming_path(old).write_bytes(PDF[:10] + b"OLD BYTES")  # the slow phone finally finishes

    assert store.stage(old, "application/pdf") is False  # not promoted
    assert not (store.staging / upload_id).exists()
    assert store.release_link(old) is False  # and it does not free the link
    assert store.begin_upload(token) == UPLOAD_IN_PROGRESS  # the new attempt still holds it
    assert store.incoming_path(new).read_bytes() == PDF  # the new file was not touched

    assert store.stage(new, "application/pdf") is True  # the new one ends normally
    assert (store.staging / upload_id).read_bytes() == PDF
    assert store.staged(upload_id, "health", str(10000001)).media_type == "application/pdf"


def test_an_old_request_that_loses_its_turn_deletes_only_its_own_file(tmp_path, caplog):
    """The same thing through the route, with two requests alive at once."""
    server, _http, store, clock, path, upload_id = _link(tmp_path)
    app = wrap_app(server.streamable_http_app(), PEPPER)
    caplog.set_level("INFO", logger="personal_brain.events")
    answers: dict[str, int] = {}

    async def scenario():
        gates = {"old": asyncio.Event(), "new": asyncio.Event()}

        def request(name, first, rest):
            queue = [first]

            async def receive():
                if queue:
                    return {"type": "http.request", "body": queue.pop(0), "more_body": True}
                await gates[name].wait()
                return {"type": "http.request", "body": rest, "more_body": False}

            async def send(message):
                if message["type"] == "http.response.start":
                    answers[name] = message["status"]

            return asyncio.ensure_future(app(_asgi_scope(path), receive, send))

        async def partial_files(count):
            for _ in range(300):
                files = sorted(p.name for p in _incoming(tmp_path))
                if len(files) == count:
                    return files
                await asyncio.sleep(0.01)
            raise AssertionError(f"expected {count} partial files, saw {len(_incoming(tmp_path))}")

        old = request("old", FILE_HEAD + PDF[:10], PDF[10:] + CLOSING)
        (old_file,) = await partial_files(1)
        clock.now += RECEIVING_STALE_SECONDS + 1  # the first try is now "abandoned"
        new = request("new", FILE_HEAD + PDF[:10], PDF[10:] + CLOSING)
        both = await partial_files(2)
        assert len(set(both)) == 2 and old_file in both  # two files, never the same one
        new_file = next(name for name in both if name != old_file)

        gates["old"].set()  # the slow phone finishes first, after the new try took over
        await old
        assert answers["old"] == 409  # upload_in_progress: it lost its turn
        assert sorted(p.name for p in _incoming(tmp_path)) == [new_file]  # only its own file is gone
        assert not (store.staging / upload_id).exists()  # nothing promoted, the link is not free
        assert store.begin_upload(path.rsplit("/", 1)[1]) == UPLOAD_IN_PROGRESS

        gates["new"].set()  # the new try ends normally
        await new
        assert answers["new"] == 303

    asyncio.run(scenario())
    assert _incoming(tmp_path) == []
    assert (store.staging / upload_id).read_bytes() == PDF  # the new try's bytes, not a mix
