"""Tracking checklists (ADR 020). Fictional data only."""

from __future__ import annotations

import io
import re
from pathlib import Path

from writehelpers import commit_count, entry, make_writer

from personal_brain import events
from personal_brain.records import DOMAINS, parse_record, validate_records
from personal_brain.search import open_items, read_entry
from personal_brain.tracking import parse_checklist, tracking_path, tracking_record_id
from personal_brain.writes import Writer

ALL = sorted(DOMAINS)
VITAMIN = "rx-2026-05-08-vitamin-d"
EXAMPLE_REL = "health/tracking/rx-2026-05-08-vitamin-d.md"
ITEMS = [
    {"text": "Vitamin D 2,000 IU daily", "kind": "medication"},
    {"text": "Blood panel in three months", "kind": "exam"},
]


def _fresh(writer: Writer, title="Fictional saline spray for tracking", date="2026-07-14"):
    result = writer.add_entry(**entry(title=title, date=date), write_domains=ALL, subject="test")
    assert "id" in result
    return result["id"], result["source"]


def _track(writer: Writer, record_id, items=None, status="open", date=None, read=ALL, write=ALL):
    return writer.track_items(
        record_id,
        ITEMS if items is None else items,
        status=status,
        date=date,
        read_domains=read,
        write_domains=write,
    )


def _set(writer: Writer, record_id, items=None, status="done", date=None, note=None, read=ALL, write=ALL):
    return writer.set_item_status(
        record_id,
        [1] if items is None else items,
        status,
        date=date,
        note=note,
        read_domains=read,
        write_domains=write,
    )


def _bytes(root, rel) -> bytes:
    return (root / rel).read_bytes()


# --- create and append -----------------------------------------------------------------


def test_checklist_is_created_open_and_a_second_call_appends(tmp_path):
    writer, root, repo, _db = make_writer(tmp_path)
    record_id, source = _fresh(writer)
    before = _bytes(root, source)
    first = _track(writer, record_id, items=ITEMS[:1])
    assert first["created"] is True
    assert first["items_total"] == 1
    assert first["tracking"] == {"open": 1, "done": 0, "wont_do": 0}
    assert repo.run("log", "-1", "--format=%s") == f"track {record_id}"
    second = _track(writer, record_id, items=ITEMS[1:])
    assert second["created"] is False
    assert second["items_added"] == 1
    assert second["items_total"] == 2
    assert second["tracking"]["open"] == 2
    rel = first["source"]
    parsed = parse_record((root / rel).read_text(encoding="utf-8"), rel)
    assert parsed.event_type == "tracking"
    assert parsed.tracks == record_id
    assert parsed.review_status == "confirmed"
    assert parsed.id == f"{record_id}-tracking"
    items, errors = parse_checklist(parsed.body)
    assert errors == []
    assert [item.text for item in items] == [ITEMS[0]["text"], ITEMS[1]["text"]]
    assert {item.status for item in items} == {"open"}
    assert _bytes(root, source) == before


def test_status_done_on_creation_marks_every_new_item_with_or_without_a_date(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    record_id, source = _fresh(writer)
    before = _bytes(root, source)
    no_date = _track(writer, record_id, items=ITEMS[:1], status="done")
    assert no_date["tracking"] == {"open": 0, "done": 1, "wont_do": 0}
    with_date = _track(writer, record_id, items=ITEMS[1:], status="done", date="2026-05-10")
    assert with_date["tracking"]["done"] == 2
    rel = no_date["source"]
    items, _ = parse_checklist(parse_record((root / rel).read_text(encoding="utf-8"), rel).body)
    assert items[0].date is None
    assert items[1].date == "2026-05-10"
    assert _bytes(root, source) == before


# --- set_item_status and line endings --------------------------------------------------


def test_set_item_status_changes_only_target_lines_and_keeps_crlf(tmp_path):
    writer, root, repo, _db = make_writer(tmp_path)
    record_id, source = _fresh(writer)
    created = _track(writer, record_id)
    rel = created["source"]
    path = root / rel
    crlf = path.read_bytes().replace(b"\n", b"\r\n")
    path.write_bytes(crlf)
    repo.commit([rel], "fictional crlf tracking")
    before_tracked = _bytes(root, source)
    result = _set(writer, record_id, items=[1], status="done", date="2026-05-11")
    assert result["updated"] == [1]
    assert result["tracking"] == {"open": 1, "done": 1, "wont_do": 0}
    raw = path.read_bytes()
    assert raw.count(b"\r\n") == raw.count(b"\n") and b"\r\n" in raw
    items, _ = parse_checklist(parse_record(raw.decode("utf-8"), rel).body)
    assert items[0].status == "done" and items[0].date == "2026-05-11"
    assert items[1].status == "open" and items[1].date is None
    def checklist_lines(blob: bytes) -> list[bytes]:
        return [line for line in blob.splitlines(keepends=True) if line.lstrip().startswith(b"- [")]

    old_items, new_items = checklist_lines(crlf), checklist_lines(raw)
    first_old, second_old = old_items[0], old_items[1]
    first_new, second_new = new_items[0], new_items[1]
    assert first_old != first_new
    assert second_old == second_new
    assert _bytes(root, source) == before_tracked


def test_item_position_that_does_not_exist_writes_nothing(tmp_path):
    writer, root, repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    created = _track(writer, record_id)
    before_track = _bytes(root, created["source"])
    before_count = commit_count(repo)
    result = _set(writer, record_id, items=[9], status="done")
    assert result == {"error": "item_not_found"}
    assert _bytes(root, created["source"]) == before_track
    assert commit_count(repo) == before_count


def test_pipe_in_text_or_note_is_refused(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    assert _track(writer, record_id, items=[{"text": "one | two", "kind": "other"}]) == {
        "error": "invalid_item"
    }
    created = _track(writer, record_id)
    before = _bytes(root, created["source"])
    assert _set(writer, record_id, note="because | of this") == {"error": "invalid_item"}
    assert _bytes(root, created["source"]) == before


def test_untrackable_type_is_refused_and_the_record_is_untouched(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    use_id = "use-2026-02-omeprazole"
    rel = "health/medications/2026-02-use-omeprazole.md"
    before = _bytes(root, rel)
    assert _track(writer, use_id) == {"error": "untrackable_type"}
    assert _bytes(root, rel) == before
    assert not (root / tracking_path("health", use_id)).exists()


def test_training_record_is_untrackable(tmp_path):
    writer, _root, _repo, _db = make_writer(tmp_path)
    assert _track(writer, "train-method-progressive-overload") == {"error": "untrackable_type"}


# --- open_items and read_entry ---------------------------------------------------------


def test_open_items_returns_only_open_oldest_first_and_respects_before(tmp_path):
    writer, _root, _repo, db = make_writer(tmp_path)
    older_id, _ = _fresh(writer, title="Fictional older spray", date="2026-03-12")
    newer_id, _ = _fresh(writer, title="Fictional newer spray", date="2026-05-08")
    _track(writer, older_id, items=[{"text": "Apply moisturizer daily", "kind": "medication"}])
    _track(writer, newer_id)
    _set(writer, newer_id, items=[1], status="done")
    found = [item for item in open_items(db) if item["id"] in {older_id, newer_id}]
    assert [item["id"] for item in found] == [older_id, newer_id]
    assert found[0]["position"] == 1
    assert found[1]["position"] == 2
    assert found[1]["text"] == ITEMS[1]["text"]
    assert found[1]["kind"] == "exam"
    older = [item for item in open_items(db, before="2026-05-01") if item["id"] in {older_id, newer_id}]
    assert [item["id"] for item in older] == [older_id]
    assert open_items(db, before="2026-01") == []
    assert open_items(db, before="2026-13") == {"error": "invalid_date"}


def test_read_entry_returns_a_tracking_summary_and_keeps_review_status(tmp_path):
    writer, _root, _repo, db = make_writer(tmp_path)
    # A pending new record with all items done stays pending.
    record_id, _source = _fresh(writer)
    _track(writer, record_id, status="done")
    entry = read_entry(db, record_id)
    assert entry["review_status"] == "pending"
    assert entry["tracking"] == {"open": 0, "done": 2, "wont_do": 0}
    # The fictional confirmed example keeps confirmed, with mixed item states.
    example = read_entry(db, VITAMIN)
    assert example["review_status"] == "confirmed"
    assert example["tracking"] == {"open": 1, "done": 1, "wont_do": 1}
    tracking = read_entry(db, f"{VITAMIN}-tracking")
    assert tracking["event_type"] == "tracking"
    assert tracking["tracks"] == VITAMIN
    assert "tracking" not in tracking


# --- tolerant reader -------------------------------------------------------------------


def test_unknown_marker_is_reported_without_hiding_other_items(tmp_path):
    writer, root, _repo, db = make_writer(tmp_path)
    text = (root / EXAMPLE_REL).read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    inserted = []
    added = False
    for line in lines:
        inserted.append(line)
        if not added and line.lstrip().startswith("- ["):
            ending = "\r\n" if line.endswith("\r\n") else "\n"
            inserted.append(f"- [?] Hand-edited unknown marker (other){ending}")
            added = True
    (root / EXAMPLE_REL).write_text("".join(inserted), encoding="utf-8")
    records, errors = validate_records(root)
    codes = [error.code for error in errors]
    assert "invalid_tracking_item" in codes
    assert all(error.fatal is False for error in errors if error.code == "invalid_tracking_item")
    tracking = next(record for record in records if record.id == f"{VITAMIN}-tracking")
    items, item_errors = parse_checklist(tracking.body, tracking.source)
    assert len(item_errors) == 1
    assert items[1].invalid is True and items[1].position == 2
    assert items[0].status == "done" and items[2].status == "open"
    writer.refresher.rebuild()
    vitamin_open = [item for item in open_items(db) if item["id"] == VITAMIN]
    assert [item["position"] for item in vitamin_open] == [3]
    assert all(item["text"] != "Hand-edited unknown marker" for item in vitamin_open)


# --- logs ------------------------------------------------------------------------------


def test_tracking_logs_carry_only_the_result_code(tmp_path):
    writer, _root, _repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    stream = io.StringIO()
    events.configure_event_logging(stream=stream, ref_key="fictional-pepper-for-refs")
    try:
        canary_text = "CANARYITEM7f3a"
        canary_note = "CANARYNOTE91c2"
        result = _track(writer, record_id, items=[{"text": f"Fictional {canary_text}", "kind": "other"}])
        assert "error" not in result
        _set(writer, record_id, items=[1], status="wont_do", note=canary_note)
        _track(writer, "use-2026-02-omeprazole")
        _set(writer, record_id, items=[9], status="done")
    finally:
        for handler in list(events.logger.handlers):
            if getattr(handler, "stream", None) is stream:
                events.logger.removeHandler(handler)
        events.set_ref_key(None)
    output = stream.getvalue()
    assert canary_text not in output
    assert canary_note not in output
    assert record_id not in output
    assert "CANARY" not in output
    lines = output.strip().splitlines()
    assert lines == [
        lines[0][:20] + " tracking.created ok",
        lines[1][:20] + " tracking.updated ok",
        lines[2][:20] + " tracking.created untrackable_type",
        lines[3][:20] + " tracking.updated item_not_found",
    ]
    assert all("ref=" not in line for line in lines)
    assert all(re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z ", line) for line in lines)


# --- scopes, ids, limits ---------------------------------------------------------------


def test_missing_write_scope_is_insufficient_and_missing_read_scope_looks_like_not_found(tmp_path):
    writer, _root, _repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    assert _track(writer, record_id, read=["health"], write=["training"]) == {"error": "insufficient_scope"}
    hidden = _track(writer, record_id, read=["training"], write=["health"])
    missing = _track(writer, "does-not-exist")
    assert hidden == missing == {"error": "not_found"}


def test_too_many_items_are_refused(tmp_path):
    writer, _root, repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    too_many = [{"text": f"Item {i}", "kind": "other"} for i in range(21)]
    assert _track(writer, record_id, items=too_many) == {"error": "too_many_items"}
    _track(writer, record_id, items=[{"text": f"Item {i}", "kind": "other"} for i in range(20)])
    before = commit_count(repo)
    assert _track(writer, record_id, items=[{"text": f"Item {i}", "kind": "other"} for i in range(11)]) == {
        "error": "too_many_items"
    }
    assert commit_count(repo) == before


def test_date_without_done_is_invalid(tmp_path):
    writer, _root, _repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    assert _track(writer, record_id, date="2026-05-10") == {"error": "invalid_date"}
    _track(writer, record_id)
    assert _set(writer, record_id, status="wont_do", date="2026-05-10") == {"error": "invalid_date"}


def test_long_tracked_id_still_gets_a_valid_tracking_id(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    added = writer.add_entry(
        **entry(
            title="Fictional prescription with a deliberately long title for the id",
            date="2026-08-21",
        ),
        write_domains=ALL,
        subject="test",
    )
    result = _track(writer, added["id"], items=ITEMS[:1])
    assert "error" not in result
    if tracking_record_id(added["id"]) is None:
        parsed = parse_record((root / result["source"]).read_text(encoding="utf-8"), result["source"])
        assert parsed.id != f"{added['id']}-tracking"
    else:
        parsed = parse_record((root / result["source"]).read_text(encoding="utf-8"), result["source"])
        assert parsed.id == f"{added['id']}-tracking"
    assert parsed.tracks == added["id"]
    assert re.fullmatch(r"[a-z0-9][a-z0-9-]{2,63}", parsed.id)


def test_example_tracking_file_is_valid():
    example = Path(__file__).resolve().parent.parent / "examples" / "records" / EXAMPLE_REL
    record = parse_record(example.read_text(encoding="utf-8"), EXAMPLE_REL)
    items, errors = parse_checklist(record.body)
    assert errors == []
    assert record.tracks == VITAMIN
    assert [item.status for item in items] == ["done", "open", "wont_do"]


def test_open_items_of_the_example_skips_done_and_wont_do(db):
    found = [item for item in open_items(db) if item["id"] == VITAMIN]
    assert len(found) == 1
    assert found[0]["position"] == 2
    assert found[0]["kind"] == "exam"


# --- tool registration -----------------------------------------------------------------


def test_open_items_is_a_read_tool_and_write_tools_need_a_writer(db, tmp_path):
    import asyncio

    from personal_brain.server import create_server

    read_only = {tool.name: tool for tool in asyncio.run(create_server(db).list_tools())}
    assert sorted(read_only) == ["open_items", "read_entry", "search"]
    for name in ("search", "read_entry", "open_items",):
        description = read_only[name].description
        assert "pending" in description and "open" in description
        assert read_only[name].annotations.read_only_hint is True
    writer, _root, _repo, writable_db = make_writer(tmp_path)
    tools = {tool.name: tool for tool in asyncio.run(create_server(writable_db, writer=writer).list_tools())}
    assert "track_items" in tools and "set_item_status" in tools
    assert tools["track_items"].annotations.read_only_hint is False
    assert tools["track_items"].annotations.destructive_hint is False
    assert tools["track_items"].annotations.idempotent_hint is False
    assert "approve the list" in tools["track_items"].description
    assert "this conversation" in tools["set_item_status"].description
    assert "document" in tools["set_item_status"].description
    confirm = tools["confirm_entry"].description
    assert "transcription" in confirm and "open" in confirm


# --- review adjustments (PR #14) ------------------------------------------------


def test_missing_kind_is_other_and_unreadable_date_is_only_a_warning():
    body = (
        "- [ ] Hand-written moisturiser\n"
        "- [ ] Blood panel (exam) | done: not-a-date\n"
        "- [x] Already taken (medication) | done: also-bad\n"
    )
    items, errors = parse_checklist(body)
    assert [item.kind for item in items] == ["other", "exam", "medication"]
    assert [item.invalid for item in items] == [False, False, False]
    assert items[0].status == "open" and items[1].status == "open" and items[2].status == "done"
    assert items[1].date is None and items[2].date is None
    assert {error.code for error in errors} == {"invalid_tracking_date"}
    assert all(error.fatal is False for error in errors)


def test_positions_are_counted_after_the_front_matter_and_not_on_unicode_separators():
    from personal_brain.tracking import checklist_of_text, split_lines

    text = (
        "---\n"
        "id: t\n"
        "event_type: tracking\n"
        "date: 2026-05-08\n"
        "tracks: rec\n"
        "review_status: confirmed\n"
        "title: Tracking: X\n"
        "---\n"
        "intro line\n"
        "- [ ] First (other)\n"
        "- [ ] Second (other)\u2028- [ ] Not a new line (other)\n"
    )
    items, errors = checklist_of_text(text)
    assert errors == []
    assert [item.position for item in items] == [1, 2]
    assert items[1].text.startswith("Second")
    assert "Not a new line" in items[1].text
    # U+2028 is not a line break here: the file has two item lines, not three.
    assert len(split_lines(text)) == 11


def test_diff_rejects_a_line_inserted_in_the_middle_or_a_change_outside_the_target():
    from personal_brain.tracking import (
        only_appended_item_lines,
        only_target_item_lines_changed,
    )

    front = (
        "---\n"
        "id: t\n"
        "event_type: tracking\n"
        "date: 2026-05-08\n"
        "tracks: rec\n"
        "review_status: confirmed\n"
        "title: Tracking: X\n"
        "---\n"
    )
    old = (front + "- [ ] One (other)\n- [ ] Two (other)\n").encode("utf-8")
    inserted = (front + "- [ ] Sneaky (other)\n- [ ] One (other)\n- [ ] Two (other)\n").encode("utf-8")
    appended = old + b"- [ ] Three (other)\n"
    assert only_appended_item_lines(old, appended, 1) is True
    assert only_appended_item_lines(old, inserted, 1) is False
    changed_other = old.replace(b"Two", b"TWOS")
    assert only_target_item_lines_changed(old, changed_other, {1}) is False
    # A real marker-only edit of item 1 is accepted.
    edited = old.replace(b"- [ ] One", b"- [x] One", 1)
    assert only_target_item_lines_changed(old, edited, {1}) is True


def test_failed_commit_on_create_deletes_the_new_file(tmp_path, monkeypatch):
    from personal_brain.gitrepo import GitError, GitRepo

    writer, root, repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    rel = tracking_path("health", record_id)
    assert not (root / rel).exists()
    head = repo.head()
    real_run = GitRepo.run

    def failing_run(self, *args):
        if args and args[0] == "commit":
            raise GitError("git_failed")
        return real_run(self, *args)

    monkeypatch.setattr(GitRepo, "run", failing_run)
    assert _track(writer, record_id) == {"error": "commit_failed"}
    monkeypatch.setattr(GitRepo, "run", real_run)
    assert not (root / rel).exists()
    assert repo.head() == head
    assert repo.run("status", "--porcelain") == ""


def test_failed_commit_on_edit_restores_the_bytes(tmp_path, monkeypatch):
    from personal_brain.gitrepo import GitError, GitRepo

    writer, root, repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    created = _track(writer, record_id)
    before = _bytes(root, created["source"])
    head = repo.head()
    real_run = GitRepo.run

    def failing_run(self, *args):
        if args and args[0] == "commit":
            raise GitError("git_failed")
        return real_run(self, *args)

    monkeypatch.setattr(GitRepo, "run", failing_run)
    assert _set(writer, record_id, items=[1], status="done") == {"error": "commit_failed"}
    monkeypatch.setattr(GitRepo, "run", real_run)
    assert _bytes(root, created["source"]) == before
    assert repo.head() == head
    assert repo.run("status", "--porcelain") == ""


def test_append_keeps_crlf_and_a_file_without_a_final_newline(tmp_path):
    writer, root, repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    created = _track(writer, record_id, items=ITEMS[:1])
    rel = created["source"]
    path = root / rel
    crlf = path.read_bytes().replace(b"\n", b"\r\n")
    path.write_bytes(crlf)
    repo.commit([rel], "fictional crlf tracking")
    appended = _track(writer, record_id, items=ITEMS[1:])
    assert appended["created"] is False
    raw = path.read_bytes()
    assert raw.startswith(crlf)
    assert raw.count(b"\r\n") == raw.count(b"\n") and b"Blood panel" in raw

    other_id, _ = _fresh(writer, title="Fictional second spray", date="2026-07-15")
    other = _track(writer, other_id, items=ITEMS[:1])
    other_path = root / other["source"]
    stripped = other_path.read_bytes()
    assert stripped.endswith(b"\n")
    stripped = stripped[:-1]
    other_path.write_bytes(stripped)
    repo.commit([other["source"]], "fictional no final newline")
    again = _track(writer, other_id, items=ITEMS[1:])
    assert again["created"] is False
    new = other_path.read_bytes()
    assert new.startswith(stripped + b"\n")
    assert ITEMS[1]["text"].encode() in new


def test_hand_written_item_without_kind_appears_in_open_items_as_other(tmp_path):
    writer, root, _repo, db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    created = _track(writer, record_id, items=ITEMS[:1])
    path = root / created["source"]
    ending = b"\r\n" if path.read_bytes().endswith(b"\r\n") else b"\n"
    path.write_bytes(path.read_bytes() + b"- [ ] Hand-written moisturiser" + ending)
    writer.refresher.rebuild()
    found = [item for item in open_items(db) if item["id"] == record_id]
    assert any(
        item["text"] == "Hand-written moisturiser" and item["kind"] == "other" for item in found
    )


def test_set_item_status_changes_only_the_marker_and_the_done_and_note_fields(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer, title="Fictional odd spacing spray")
    created = _track(writer, record_id, items=ITEMS[:1])
    rel = created["source"]
    path = root / rel
    text = path.read_text(encoding="utf-8")
    odd = "- [ ]   Vitamin D 2,000 IU daily (medication)  |  extra: stay  | note: keep"
    text = text.replace("- [ ] Vitamin D 2,000 IU daily (medication)", odd)
    path.write_text(text, encoding="utf-8")
    result = _set(writer, record_id, items=[1], status="done", date="2026-05-11")
    assert "error" not in result
    raw = path.read_text(encoding="utf-8")
    assert "  |  extra: stay" in raw
    assert "note: keep" in raw
    assert "   Vitamin D 2,000 IU daily (medication)  |" in raw
    assert "- [x]   Vitamin D" in raw or "- [X]   Vitamin D" in raw
    assert "done: 2026-05-11" in raw
    items, errors = parse_checklist(parse_record(raw, rel).body)
    assert errors == []
    assert items[0].status == "done" and items[0].date == "2026-05-11"
    assert items[0].note == "keep" and items[0].kind == "medication"


def test_search_leaves_tracking_out_unless_the_filter_asks_for_it(db):
    from personal_brain.search import search

    results = search(db, "vitamin")
    assert results
    assert all(row["event_type"] != "tracking" for row in results)
    assert any(row["id"] == VITAMIN for row in results)
    only_tracking = search(db, "vitamin", event_type="tracking")
    assert only_tracking
    assert all(row["event_type"] == "tracking" for row in only_tracking)
    assert any(row["id"] == f"{VITAMIN}-tracking" for row in only_tracking)


def test_tracks_that_do_not_match_the_requested_id_is_invalid_record(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer)
    created = _track(writer, record_id, items=ITEMS[:1])
    path = root / created["source"]
    before = path.read_bytes()
    text = path.read_text(encoding="utf-8").replace(f"tracks: {record_id}", "tracks: enc-2026-01-20-gastro")
    path.write_bytes(text.encode("utf-8"))
    mutated = path.read_bytes()
    assert _track(writer, record_id, items=ITEMS[1:]) == {"error": "invalid_record"}
    assert path.read_bytes() == mutated
    assert _set(writer, record_id, items=[1], status="done") == {"error": "invalid_record"}
    assert path.read_bytes() == mutated
    assert before != mutated


# --- an item line with no text (ADR 020, section 6) -------------------------------------

def test_marker_with_no_text_is_an_item_with_or_without_trailing_space():
    body_bare = "- [x]\n- [ ] Fictional follow-up call (other)\n"
    body_space = "- [x] \n- [ ] Fictional follow-up call (other)\n"
    bare, bare_errors = parse_checklist(body_bare)
    spaced, spaced_errors = parse_checklist(body_space)
    assert bare_errors == spaced_errors == []
    assert [(i.position, i.text, i.status) for i in bare] == [
        (1, "", "done"),
        (2, "Fictional follow-up call", "open"),
    ]
    assert [(i.position, i.text, i.status) for i in spaced] == [(i.position, i.text, i.status) for i in bare]


def test_marker_glued_to_text_is_not_an_item():
    items, errors = parse_checklist("- [x]Fictional glued text\n- [ ] Fictional item (other)\n")
    assert errors == []
    assert [(i.position, i.text) for i in items] == [(1, "Fictional item")]


def test_set_item_status_on_an_item_with_no_text(tmp_path):
    writer, root, _repo, _db = make_writer(tmp_path)
    record_id, _source = _fresh(writer, title="Fictional empty line spray")
    created = _track(writer, record_id, items=ITEMS)
    path = root / created["source"]
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("- [ ] Vitamin D 2,000 IU daily (medication)", "- [ ]"), encoding="utf-8")
    result = _set(writer, record_id, items=[1], status="done", date="2026-05-11", note="fictional")
    assert "error" not in result
    raw = path.read_text(encoding="utf-8")
    assert "- [x] | done: 2026-05-11 | note: fictional" in raw
    items, errors = parse_checklist(parse_record(raw, created["source"]).body)
    assert errors == []
    assert items[0].text == "" and items[0].status == "done" and items[0].date == "2026-05-11"
    assert items[1].position == 2 and items[1].text == "Blood panel in three months"
    assert _set(writer, record_id, items=[2], status="wont_do") != {"error": "item_not_found"}


def test_open_item_with_no_text_is_listed_by_open_items(tmp_path):
    writer, root, _repo, db = make_writer(tmp_path)
    record_id, _source = _fresh(writer, title="Fictional empty open spray")
    created = _track(writer, record_id, items=ITEMS)
    path = root / created["source"]
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("- [ ] Vitamin D 2,000 IU daily (medication)", "- [ ]"), encoding="utf-8")
    writer.refresher.rebuild()
    found = [item for item in open_items(db) if item["id"] == record_id]
    assert [(item["position"], item["text"], item["kind"]) for item in found] == [
        (1, "", "other"),
        (2, ITEMS[1]["text"], "exam"),
    ]
