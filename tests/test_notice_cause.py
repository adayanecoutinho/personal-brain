"""When most records are invalid, the notice says so and that waiting does not fix it.

When search is out of date for any other reason, a read also says not to save again.

The amendment of 2026-12-30 in docs/adr/027-serve-without-invalid-records.md. Fictional data
only. The texts are written out here on purpose, so a change in the code cannot change them too.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
import test_index_notice as base
import test_notice_limits as limits
from test_index_notice import (
    ALL_TOOLS,
    FOLLOW_UP,
    WRITES,
    body,
    broken,
    call,
    commit,
    note,
    put,
    search,
)
from test_notice_limits import (
    CHECKED,
    LIMITED,
    OLD,
    OUTSIDE,
    PLAIN,
    READS,
    REFUSED,
    SAVED,
    STUDY_ENTRY,
    ask,
    notice_in,
)
from writehelpers import commit_count, entry, make_writer

from personal_brain import cli, refresh, writes
from personal_brain import search as queries
from personal_brain.records import validate_records
from personal_brain.server import create_server

CAUSE = (
    "Search is out of date because most stored records have errors or are in the wrong place. "
    "Waiting does not fix it: recent records and changes will not appear until this is fixed. If "
    "an earlier answer from this server said that a change was saved, it was saved then, even if "
    "it cannot be found now. Do not save it again, now or later, just because it cannot be found."
)
CAUSE_SAVED = (
    "Most stored records have errors or are in the wrong place, and waiting does not fix it: the "
    "change will not appear until this is fixed. Do not save it again later just because it "
    "cannot be found."
)

# The fixtures of the older files: `live` has a clock, `brain` has signed tokens.
live, template, make_brain, brain = base.live, limits.template, limits.make_brain, limits.brain


def left_out(count: int) -> str:
    return f"{count} records are out of search because they have errors."


def add_invalid(one, domain: str, margin: int) -> list[Path]:
    """`margin` more invalid files than valid ones, all in `domain` ("" is outside the folders)."""
    count = len(validate_records(one.root)[0]) + margin
    folder = {"health": "health/encounters/", "training": "training/restrictions/",
              "studies": "studies/sources/", "": ""}[domain]
    return [put(one.root, f"{folder}secret-name-{n}.md", "no front matter") for n in range(count)]


def most_invalid(one, domain: str = "health", margin: int = 5) -> list[Path]:
    """The last rebuild found more invalid records than valid ones."""
    paths = add_invalid(one, domain, margin)
    commit(one.repo)
    assert one.refresher.rebuild() is False
    return paths


def drop_table(db: Path) -> None:
    """An index as an older version builds it."""
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE index_skipped")
    conn.close()


def deny_a_folder(monkeypatch) -> None:
    real = os.scandir

    def denied(path="."):
        if Path(path).name == "prescriptions":
            raise PermissionError(13, "x", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", denied)


def refusal(brain, tool: str, reads, **arguments) -> dict:
    result = ask(brain, tool, {"id": "missing-id", **REFUSED[tool], **arguments}, reads)
    assert result["isError"]
    return json.loads(result["content"][0]["text"])


CALLERS = pytest.mark.parametrize(
    "reads, closing", [(["health", "studies"], LIMITED), (["studies"], PLAIN)], ids=["health", "studies"]
)


# --- 1. every answer that carries the notice ----------------------------------------------------


@CALLERS
@pytest.mark.parametrize("tool", READS)
def test_every_read_gives_the_cause(brain, tool, reads, closing):
    arguments = limits.arguments_for(brain, tool)
    most_invalid(brain)
    result = ask(brain, tool, arguments, reads)  # `notice_in` compares the text with the structure
    assert not result.get("isError"), result
    assert notice_in(tool, result) == f"{CAUSE} {closing}"


@CALLERS
@pytest.mark.parametrize("tool", WRITES)
def test_every_write_says_that_waiting_does_not_help(brain, tool, reads, closing):
    arguments = limits.arguments_for(brain, tool)
    most_invalid(brain)
    before = commit_count(brain.repo)
    result = ask(brain, tool, arguments, reads)
    assert not result.get("isError"), result
    assert commit_count(brain.repo) == before + 1
    assert notice_in(tool, result) == f"{SAVED} {CAUSE_SAVED} {closing}"


@pytest.mark.parametrize("tool", REFUSED)
def test_a_refusal_gives_the_cause(brain, tool):
    """A refused write adds the count of the disk, as before."""
    count = len(most_invalid(brain))
    counted = f"{left_out(count)} " if tool in WRITES else ""
    assert refusal(brain, tool, ["health", "studies"]) == {
        "error": "not_found", "index_notice": f"{CAUSE} {counted}{LIMITED}"}
    assert refusal(brain, tool, ["studies"]) == {"error": "not_found", "index_notice": f"{CAUSE} {PLAIN}"}


def test_the_other_refusals_that_carry_the_notice_give_the_cause(brain):
    count = len(most_invalid(brain, "studies"))
    missing = refusal(brain, "set_item_status", ["studies"], id=CHECKED, items=[99])
    assert missing == {"error": "item_not_found", "index_notice": f"{CAUSE} {left_out(count)} {PLAIN}"}
    put(brain.root, f"studies/tracking/{CHECKED}.md", "no front matter")
    for tool in ("track_items", "set_item_status"):
        assert refusal(brain, tool, ["studies"], id=CHECKED) == {
            "error": "invalid_record", "index_notice": f"{CAUSE} {left_out(count + 1)} {PLAIN}"}


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_the_text_and_the_structure_agree_without_the_gateway(live, tool):
    arguments = base.arguments_for(live, tool)
    most_invalid(live)
    expected = f"{SAVED} {CAUSE_SAVED} {LIMITED}" if tool in WRITES else f"{CAUSE} {LIMITED}"
    assert base.notice_of(tool, call(live.server, tool, **arguments)) == expected


# --- 2. what counts as most records --------------------------------------------------------------


@pytest.mark.parametrize("kind", ["errors", "outside", "repeated"])
def test_only_a_majority_gives_the_cause(live, kind):
    """At a tie the index is replaced, so there is no cause to give."""
    paths = add_invalid(live, "" if kind == "outside" else "health", 0)
    if kind == "repeated":
        for path in paths:
            path.write_text(note(id="repeated-id"), encoding="utf-8")
    assert live.refresher.rebuild() is True
    tie = f"{OUTSIDE if kind == 'outside' else left_out(len(paths))} {LIMITED}"
    assert search(live.server, "omeprazole")[1] == tie

    one_more = paths[0].with_name("secret-name-more.md")
    one_more.write_text(paths[0].read_text(encoding="utf-8"), encoding="utf-8")
    assert live.refresher.rebuild() is False
    # The count is of the previous index, the one that answers.
    assert search(live.server, "omeprazole")[1] == f"{CAUSE} {tie}"


def test_a_write_that_leads_to_a_tie_updates_the_index(live):
    count = len(most_invalid(live, margin=1))
    assert search(live.server, "omeprazole")[1] == f"{CAUSE} {LIMITED}"
    added = body(call(live.server, "add_entry", **entry()))
    assert added["index_notice"] == f"{left_out(count)} {LIMITED}"
    results, notice = search(live.server, "saline")
    assert base.ids(results) == [added["id"]] and notice == f"{left_out(count)} {LIMITED}"


# --- 3. precedence -------------------------------------------------------------------------------


def test_an_older_index_and_most_records_invalid_give_the_cause(brain):
    count = len(most_invalid(brain))
    drop_table(brain.db)
    both = ["health", "studies"]
    assert notice_in("search", ask(brain, "search", {"query": "zebrafish"}, both)) == f"{CAUSE} {LIMITED}"
    assert notice_in("open_items", ask(brain, "open_items", {}, ["studies"])) == f"{CAUSE} {PLAIN}"
    assert refusal(brain, "read_entry", both)["index_notice"] == f"{CAUSE} {LIMITED}"
    assert refusal(brain, "confirm_entry", both)["index_notice"] == f"{CAUSE} {left_out(count)} {LIMITED}"
    saved = notice_in("add_entry", ask(brain, "add_entry", STUDY_ENTRY, both))
    assert saved == f"{SAVED} {CAUSE_SAVED} {LIMITED}"


def test_a_folder_that_cannot_be_listed_is_newer_than_the_cause(brain, monkeypatch):
    """The refused write has just read the disk, so the cause it remembers may be old."""
    count = len(most_invalid(brain))
    assert refusal(brain, "confirm_entry", ["health"])["index_notice"].startswith(CAUSE)
    deny_a_folder(monkeypatch)
    assert refusal(brain, "confirm_entry", ["health"])["index_notice"] == f"{OLD} {left_out(count)} {LIMITED}"


def test_a_write_whose_rebuild_fails_for_another_reason_does_not_give_the_cause(brain, monkeypatch):
    most_invalid(brain)
    first = notice_in("add_entry", ask(brain, "add_entry", STUDY_ENTRY, ["studies"]))
    assert first == f"{SAVED} {CAUSE_SAVED} {PLAIN}"
    monkeypatch.setattr(refresh, "build_index", broken)
    second = notice_in("add_entry", ask(brain, "add_entry", STUDY_ENTRY, ["studies"]))
    assert second == f"{SAVED} {PLAIN}"


def test_a_majority_only_on_the_disk_is_counted_without_the_cause(brain):
    """Only the last rebuild gives the cause, never the count of a refused write."""
    count = len(add_invalid(brain, "health", 5))
    assert refusal(brain, "confirm_entry", ["health"])["index_notice"] == f"{left_out(count)} {LIMITED}"
    assert brain.refresher.rebuild() is False
    assert refusal(brain, "confirm_entry", ["health"])["index_notice"] == f"{CAUSE} {left_out(count)} {LIMITED}"


def test_each_sentence_comes_once_and_in_order(brain):
    """Most records invalid, a file outside the folders and, at the end, an older index."""
    put(brain.root, "loose.md", note())
    assert brain.refresher.rebuild()
    count = len(most_invalid(brain))
    both = ["health", "studies"]

    def read():
        return notice_in("search", ask(brain, "search", {"query": "zebrafish"}, both))

    def saved():
        return notice_in("add_entry", ask(brain, "add_entry", STUDY_ENTRY, both))

    refused = f"{CAUSE} {left_out(count)} {OUTSIDE} {LIMITED}"
    assert read() == f"{CAUSE} {OUTSIDE} {LIMITED}"
    assert saved() == f"{SAVED} {CAUSE_SAVED} {OUTSIDE} {LIMITED}"
    assert refusal(brain, "confirm_entry", both)["index_notice"] == refused
    drop_table(brain.db)  # an older index does not know about the file outside the folders
    assert read() == f"{CAUSE} {LIMITED}"
    assert saved() == f"{SAVED} {CAUSE_SAVED} {LIMITED}"
    assert refusal(brain, "confirm_entry", both)["index_notice"] == refused


# --- 4. search out of date for another reason ----------------------------------------------------


@pytest.fixture(params=["failed_rebuild", "older_index"])
def outdated(request, brain, monkeypatch):
    """Search is out of date, and nobody knows of any record with an error."""
    if request.param == "older_index":
        drop_table(brain.db)
    else:
        monkeypatch.setattr(refresh, "build_index", broken)
        assert brain.refresher.rebuild() is False
    return brain


def says_not_to_save_again(notice: str, closing: str) -> None:
    assert notice == f"{OLD} {closing}"
    assert notice.count("Do not save it again") == notice.count("If an earlier answer") == 1
    assert "have errors" not in notice and "wrong place" not in notice


@CALLERS
@pytest.mark.parametrize("tool", READS)
def test_every_read_says_not_to_save_again(outdated, tool, reads, closing):
    result = ask(outdated, tool, limits.arguments_for(outdated, tool), reads)
    assert not result.get("isError"), result
    says_not_to_save_again(notice_in(tool, result), closing)


@CALLERS
@pytest.mark.parametrize("tool", REFUSED)
def test_every_refusal_says_not_to_save_again(outdated, tool, reads, closing):
    answer = refusal(outdated, tool, reads)
    assert answer["error"] == "not_found"
    says_not_to_save_again(answer["index_notice"], closing)


@CALLERS
@pytest.mark.parametrize("tool", WRITES)
def test_a_write_not_indexed_for_another_reason_keeps_its_text(brain, monkeypatch, tool, reads, closing):
    """It already says not to save again, so the text for the reads is not repeated."""
    arguments = limits.arguments_for(brain, tool)
    monkeypatch.setattr(refresh, "build_index", broken)
    assert notice_in(tool, ask(brain, tool, arguments, reads)) == f"{SAVED} {closing}"


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_a_few_errors_in_an_up_to_date_index_do_not_mention_saving(brain, tool):
    arguments = limits.arguments_for(brain, tool)
    limits.lose(brain, ["health", "studies"])
    notice = notice_in(tool, ask(brain, tool, arguments, ["health", "studies"]))
    assert notice == f"{left_out(2)} {LIMITED}"


# --- 5. how long the cause lasts ----------------------------------------------------------------


def restart(brain) -> None:
    """The service starts again on the same files, as `serve` does it."""
    brain.refresher = cli._first_index(brain.root, brain.db)
    brain.writer = writes.Writer(brain.root, brain.refresher, repo=brain.repo, uploads=brain.store)
    brain.server = create_server(
        brain.db, writer=brain.writer, uploads=brain.store, refresher=brain.refresher,
        public_url="https://files.example.invalid", gateway=True,
    )


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_every_tool_gives_the_cause_from_the_start(brain, tool):
    """The errors appeared while the service was down."""
    arguments = limits.arguments_for(brain, tool)
    add_invalid(brain, "health", 5)
    commit(brain.repo)
    restart(brain)
    result = ask(brain, tool, arguments, ["health", "studies"])
    assert not result.get("isError"), result
    expected = f"{SAVED} {CAUSE_SAVED} {LIMITED}" if tool in WRITES else f"{CAUSE} {LIMITED}"
    assert notice_in(tool, result) == expected


@pytest.mark.parametrize("tool", REFUSED)
def test_every_refusal_gives_the_cause_from_the_start(brain, tool):
    count = len(add_invalid(brain, "health", 5))
    commit(brain.repo)
    restart(brain)
    counted = f"{left_out(count)} " if tool in WRITES else ""
    assert refusal(brain, tool, ["health", "studies"]) == {
        "error": "not_found", "index_notice": f"{CAUSE} {counted}{LIMITED}"}


def test_the_cause_is_found_again_after_a_restart(tmp_path, monkeypatch):
    _writer, root, repo, db = make_writer(tmp_path)
    base.spoil_most(root)
    commit(repo)
    for _start in range(2):
        code, refresher = base.start(monkeypatch, root, db, semantic="off")
        assert code == 0
        results, notice = search(create_server(db, refresher=refresher), "omeprazole")
        assert results and notice == f"{CAUSE} {LIMITED}"


def test_a_fix_without_a_commit_ends_the_cause_after_30_seconds(live):
    paths = add_invalid(live, "health", 5)
    commit(live.repo)
    live.tick()
    assert search(live.server, "omeprazole")[1] == f"{CAUSE} {LIMITED}"
    for path in paths:
        path.unlink()
    assert search(live.server, "omeprazole")[1] == f"{CAUSE} {LIMITED}"
    live.tick()
    assert search(live.server, "omeprazole")[1] is None


def test_the_cause_changes_without_a_commit(live, monkeypatch):
    most_invalid(live)
    real = refresh.build_index
    for build, sentence in ((real, CAUSE), (broken, OLD), (real, CAUSE)):
        monkeypatch.setattr(refresh, "build_index", build)
        live.tick()
        assert search(live.server, "omeprazole")[1] == f"{sentence} {LIMITED}"


def test_marking_the_index_as_current_ends_the_cause(live):
    most_invalid(live)
    assert search(live.server, "omeprazole")[1] == f"{CAUSE} {LIMITED}"
    live.refresher.mark_indexed()
    assert search(live.server, "omeprazole")[1] is None


@pytest.mark.parametrize("failure", ["exception", "folder"])
def test_another_failure_does_not_mention_records_with_errors(live, monkeypatch, failure):
    """Even with most records invalid: the rebuild did not get far enough to know."""
    add_invalid(live, "health", 5)
    if failure == "folder":
        deny_a_folder(monkeypatch)
    else:
        monkeypatch.setattr(refresh, "build_index", broken)
    assert live.refresher.rebuild() is False
    assert search(live.server, "omeprazole")[1] == f"{OLD} {LIMITED}"
    assert body(call(live.server, "add_entry", **entry()))["index_notice"] == f"{SAVED} {LIMITED}"


def test_what_was_saved_meanwhile_is_there_once_after_the_fix(live):
    """A new and different record is still saved, and nothing needs to be saved again."""
    paths = most_invalid(live)
    titles = {"quartz": "Fictional quartz", "basalt": "Fictional basalt"}
    added = {}
    for word, title in titles.items():
        answer = body(call(live.server, "add_entry", **entry(title=title)))
        assert answer["index_notice"] == f"{SAVED} {CAUSE_SAVED} {LIMITED}"
        assert (live.root / answer["source"]).is_file()
        assert search(live.server, word) == ([], f"{CAUSE} {LIMITED}")
        added[word] = answer["id"]
    for path in paths:
        path.unlink()
    commit(live.repo)
    live.tick()
    for word, title in titles.items():
        results, notice = search(live.server, word)
        assert base.ids(results) == [added[word]] and notice is None
        assert sum(title in p.read_text(encoding="utf-8") for p in live.root.rglob("*.md")) == 1


# --- 6. who cannot read the domain does not learn where the errors are ---------------------------


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_a_client_of_studies_gets_the_same_answer_wherever_the_errors_are(make_brain, monkeypatch, tool):
    brains = {domain: make_brain(f"brain-{domain}") for domain in ("health", "training", "studies", "")}
    for domain, one in brains.items():
        one.arguments = limits.arguments_for(one, tool)
        most_invalid(one, domain)
    limits.fixed_names(monkeypatch)
    answers = [ask(one, tool, one.arguments, ["studies"]) for one in brains.values()]
    expected = f"{SAVED} {CAUSE_SAVED} {PLAIN}" if tool in WRITES else f"{CAUSE} {PLAIN}"
    assert notice_in(tool, answers[0]) == expected
    assert all(answer == answers[0] for answer in answers)


def test_a_refused_write_counts_only_the_errors_the_client_can_read(make_brain):
    counts = {}
    for domain in ("health", "training", "studies"):
        one = make_brain(f"brain-{domain}")
        counts[domain] = len(most_invalid(one, domain))
        one.notice = refusal(one, "confirm_entry", ["studies"])["index_notice"]
        expected = f"{left_out(counts[domain])} " if domain == "studies" else ""
        assert one.notice == f"{CAUSE} {expected}{PLAIN}", domain


# --- 7. a rebuild in the middle of an answer -----------------------------------------------------


READ_ARGUMENTS = {
    "search": {"query": "zebrafish"},
    "read_entry": {"id": "good-note"},
    "open_items": {},
    "create_download_link": {"id": "good-note", "name": "x.pdf"},
}


def fail_as(live, monkeypatch, cause: str) -> None:
    """The next rebuilds fail for this reason."""
    monkeypatch.setattr(refresh, "build_index", live.real_build if cause == CAUSE else broken)


def in_the_middle(live, monkeypatch, tool: str, happens) -> None:
    """`happens` runs once the answer has been read from the index and before it leaves."""
    module, name = {
        "confirm_entry": (writes, "read_skipped"),
        "create_download_link": (queries, "read_entry"),
    }.get(tool, (queries, tool))
    real = getattr(module, name)

    def wrapped(*args, **kwargs):
        answer = real(*args, **kwargs)
        happens()
        return answer

    monkeypatch.setattr(module, name, wrapped)


@pytest.mark.parametrize("first, then", [(CAUSE, OLD), (OLD, CAUSE)], ids=["mass_to_other", "other_to_mass"])
@pytest.mark.parametrize("tool", [*READ_ARGUMENTS, "confirm_entry"])
def test_a_new_failure_in_the_middle_of_an_answer_does_not_change_its_cause(
    live, monkeypatch, tool, first, then
):
    if tool == "confirm_entry":
        call(live.server, tool, id=FOLLOW_UP)  # the next one changes nothing and is not a write
    live.real_build = refresh.build_index
    add_invalid(live, "health", 5)
    fail_as(live, monkeypatch, first)
    assert live.refresher.rebuild() is False
    rebuilds = []

    def another_call_fails():
        fail_as(live, monkeypatch, then)
        rebuilds.append(live.refresher.rebuild())

    arguments = READ_ARGUMENTS.get(tool, {"id": FOLLOW_UP})
    with monkeypatch.context() as patch:
        in_the_middle(live, patch, tool, another_call_fails)
        assert base.notice_of(tool, call(live.server, tool, **arguments)) == f"{first} {LIMITED}"
        assert rebuilds == [False]
    fail_as(live, monkeypatch, then)
    assert base.notice_of(tool, call(live.server, tool, **arguments)) == f"{then} {LIMITED}"


@base.swap
@pytest.mark.parametrize("tool", [*READ_ARGUMENTS, "confirm_entry"])
def test_a_rebuild_that_works_in_the_middle_of_an_answer_does_not_drop_its_cause(live, monkeypatch, tool):
    """The answer came from the old index, so it still gives the reason."""
    if tool == "confirm_entry":
        call(live.server, tool, id=FOLLOW_UP)
    paths = most_invalid(live)
    for path in paths:
        path.unlink()
    rebuilds = []
    in_the_middle(live, monkeypatch, tool, lambda: rebuilds.append(live.refresher.rebuild()))
    result = call(live.server, tool, **READ_ARGUMENTS.get(tool, {"id": FOLLOW_UP}))
    assert rebuilds == [True]
    assert base.notice_of(tool, result) == f"{CAUSE} {LIMITED}"
