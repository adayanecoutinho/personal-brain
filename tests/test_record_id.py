"""Record ids without a repeated date (pedido 034). Fictional data only."""

from __future__ import annotations

from writehelpers import entry, make_writer

from personal_brain.records import DOMAINS
from personal_brain.search import read_entry
from personal_brain.writes import new_record_id, slugify

ALL = sorted(DOMAINS)


def _slug_of(date: str, title: str) -> str:
    """The id without its date prefix and random suffix."""
    record_id = new_record_id(date, title)
    return record_id.removeprefix(f"{date}-").rsplit("-", 1)[0]


def test_a_title_that_starts_with_the_date_gives_an_id_with_the_date_once():
    record_id = new_record_id("2026-01-15", "2026-01-15 - Routine visit (fictional)")
    assert record_id.startswith("2026-01-15-routine-visit-fictional-")
    assert record_id.count("2026-01-15") == 1


def test_a_title_without_the_date_does_not_change():
    assert _slug_of("2026-01-15", "Routine visit (fictional)") == "routine-visit-fictional"
    assert slugify("Routine visit (fictional)") == "routine-visit-fictional"  # no date: as before


def test_another_date_at_the_start_of_the_title_stays_in_the_slug():
    assert _slug_of("2026-01-15", "2026-01-10 Earlier visit") == "2026-01-10-earlier-visit"
    # a shorter record date does not eat the start of a longer date in the title
    assert _slug_of("2026-01", "2026-01-15 Visit") == "2026-01-15-visit"
    assert _slug_of("2026", "2026-01 Visit") == "2026-01-visit"


def test_a_title_that_is_only_the_date_gives_entry():
    assert _slug_of("2026-01-15", "2026-01-15") == "entry"
    assert _slug_of("2026-01-15", " 2026-01-15 - ") == "entry"
    assert new_record_id("2026-01-15", "2026-01-15").startswith("2026-01-15-entry-")


def test_separators_after_the_date_are_optional_and_partial_dates_work():
    assert _slug_of("2026-01-15", "2026-01-15Routine visit") == "routine-visit"
    assert _slug_of("2026-01-15", "2026-01-15_ routine visit") == "routine-visit"
    assert _slug_of("2026-01", "2026-01 Routine visit") == "routine-visit"
    assert _slug_of("2026", "2026: Annual checkup") == "annual-checkup"
    assert _slug_of("2026-01-15", "2026-01-150 odd") == "2026-01-150-odd"  # not a date boundary


def test_the_date_goes_before_the_slug_is_cut_to_its_limit():
    title = "2026-01-15 " + "very long fictional title " * 5
    slug = _slug_of("2026-01-15", title)
    assert slug.startswith("very-long-fictional-title") and len(slug) <= 40


def test_add_entry_stores_the_title_as_given_and_the_id_without_the_repeat(tmp_path):
    writer, root, _repo, db = make_writer(tmp_path)
    title = "2026-01-15 - Routine visit (fictional)"
    result = writer.add_entry(
        **entry(domain="health", event_type="encounter", date="2026-01-15", title=title),
        write_domains=ALL, subject="s",
    )
    assert "error" not in result, result
    assert result["id"].count("2026-01-15") == 1
    assert read_entry(db, result["id"])["title"] == title  # the stored title does not change
    assert f"title: {title}" in (root / result["source"]).read_text(encoding="utf-8")


