"""`origin` in read_entry (pedido 034). Fictional data only."""

from __future__ import annotations

import asyncio
import json

import pytest
from writehelpers import entry, make_writer

from personal_brain.index import build_index
from personal_brain.records import DOMAINS, RecordError, load_records, validate_records
from personal_brain.search import read_entry

ALL = sorted(DOMAINS)


def test_a_record_created_with_source_returns_the_same_value_as_origin(tmp_path):
    writer, _root, _repo, db = make_writer(tmp_path)
    source = "fictional photo of prescription"
    result = writer.add_entry(**entry(source=source), write_domains=ALL, subject="s")
    got = read_entry(db, result["id"])
    assert got["origin"] == source
    assert got["source"] == result["source"] and got["source"].endswith(".md")  # still the file path


def test_a_record_without_origin_has_no_origin_field(db):
    entry_ = read_entry(db, "exam-2026-04-02-blood")
    assert entry_ is not None and "origin" not in entry_
    assert entry_["source"].endswith(".md")


def _write_with_origin(root, name: str, origin_lines: str) -> str:
    rel = f"health/encounters/{name}.md"
    (root / rel).write_text(
        "---\n"
        f"id: enc-2026-03-01-{name}\nevent_type: encounter\ndate: 2026-03-01\nreview_status: pending\n"
        f"title: Fictional visit {name}\n{origin_lines}---\nFictional body.\n",
        encoding="utf-8",
    )
    return f"enc-2026-03-01-{name}"


@pytest.mark.parametrize(
    "name,lines",
    [
        ("alist", "origin:\n- one\n- two\n"),
        ("anumber", "origin: 2026\n"),
        ("amultiline", "origin: |\n  first line\n  second line\n"),
        ("aempty", "origin: ''\n"),
        ("amap", "origin:\n  where: nowhere\n"),
        ("atoolong", "origin: " + "x" * 201 + "\n"),
    ],
)
def test_an_invalid_origin_is_a_non_fatal_error_and_the_record_stays_readable(tmp_path, name, lines):
    writer, root, _repo, db = make_writer(tmp_path)
    record_id = _write_with_origin(root, name, lines)
    records, errors = validate_records(root)
    assert record_id in {r.id for r in records}
    invalid = [e for e in errors if e.code == "invalid_origin"]
    assert len(invalid) == 1 and invalid[0].fatal is False
    load_records(root)  # a non-fatal error does not stop the load
    writer.refresher.db_path.unlink(missing_ok=True)
    build_index(root, db)
    got = read_entry(db, record_id)
    assert got is not None and got["title"] == f"Fictional visit {name}" and "origin" not in got


def test_a_valid_origin_hand_written_is_returned_trimmed(tmp_path):
    _writer, root, _repo, db = make_writer(tmp_path)
    record_id = _write_with_origin(root, "good", "origin: '  fictional scanned letter  '\n")
    assert not [e for e in validate_records(root)[1] if isinstance(e, RecordError)]
    build_index(root, db)
    assert read_entry(db, record_id)["origin"] == "fictional scanned letter"


def test_search_does_not_change(db):
    from personal_brain.search import search

    assert all("origin" not in hit for hit in search(db, "blood", 5, None))


def test_the_tool_returns_origin_and_the_descriptions_say_what_each_field_is(tmp_path):
    from test_attachments import _call, _setup

    server, _http, _writer, _root, _repo, _db, _uploads, _clock = _setup(tmp_path)
    added = _call(server, "add_entry", entry(source="fictional photo of prescription"))
    got = _call(server, "read_entry", {"id": added["id"]})
    assert got["origin"] == "fictional photo of prescription" and got["source"] == added["source"]
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    add_text, read_text = tools["add_entry"].description, tools["read_entry"].description
    assert "it is stored as origin" in add_text and "must not contain the date" in add_text
    assert "source is the file path of the record in the repository" in read_text
    assert "origin is where the text came from" in read_text
    assert "source" in json.dumps(tools["add_entry"].input_schema)  # the parameter keeps its name
