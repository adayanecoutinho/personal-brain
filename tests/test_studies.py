"""The studies domain (ADR 023): study notes written by a separate agent through the gateway.

Every record, URL, client and key here is fictional. Each negative check has a positive
control with the right scope, so a refusal is never the result of a broken call.
"""

from __future__ import annotations

from test_gateway import (
    HEALTH_ID,
    READ_BOTH,
    TRAINING_ID,
    _call,
    _post,
    _rpc,
    _tools,
    assertion,
)
from writehelpers import commit_count, entry, make_writer

from personal_brain.auth.pages import consent_page
from personal_brain.auth.scopes import (
    ALL_SCOPES,
    READ_SCOPES,
    domains_from_scopes,
    write_domains_from_scopes,
)
from personal_brain.records import DOMAIN_EVENT_TYPES, DOMAINS
from personal_brain.server import create_server
from personal_brain.tracking import TRACKABLE_TYPES

STUDIES = ["brain:studies:read", "brain:studies:write"]
HEALTH_TRAINING = [
    "brain:health:read", "brain:health:write", "brain:training:read", "brain:training:write",
]
PENDING_HEALTH_ID = "fu-2026-05-allergy"
VITAMIN = "rx-2026-05-08-vitamin-d"
LESSON_URL = "https://example.invalid/fictional-course/lesson-1"


def lesson(**overrides) -> dict:
    fields = {
        "domain": "studies",
        "event_type": "source",
        "date": "2026-11-03",
        "title": "Lesson 1: fictional introduction to queues",
        "body": "Author: fictional teacher. Duration: 40 min.\n\n"
                "Queues decouple a producer from a consumer.",
        "source": LESSON_URL,
    }
    fields.update(overrides)
    return fields


def _gateway(tmp_path, domains=None):
    writer, root, repo, db = make_writer(tmp_path)
    return create_server(db, domains, writer=writer, gateway=True), root, repo


def _add_lesson(server, jti="add-lesson", **overrides):
    structured, text = _call(server, "add_entry", lesson(**overrides), STUDIES, jti=jti)
    assert "id" in structured, text
    return structured


# --- domain, scopes and consent ------------------------------------------------------


def test_studies_domain_types_and_scopes():
    assert "studies" in DOMAINS
    assert DOMAIN_EVENT_TYPES["studies"] == {"source", "course", "tracking"}
    assert "brain:studies:read" in READ_SCOPES
    assert {"brain:studies:read", "brain:studies:write"} <= set(ALL_SCOPES)
    # Write needs read, as for every domain (ADR 017).
    assert write_domains_from_scopes(["brain:studies:write"]) == []
    assert write_domains_from_scopes(STUDIES) == ["studies"]
    assert domains_from_scopes(["brain:studies:write"]) == []
    # A source is trackable, a course is not.
    assert "source" in TRACKABLE_TYPES and "course" not in TRACKABLE_TYPES
    # Health and training keep their types.
    assert DOMAIN_EVENT_TYPES["health"] == {
        "encounter", "exam", "prescription", "medication_use", "follow_up", "tracking",
    }
    assert DOMAIN_EVENT_TYPES["training"] == {"methodology", "rule", "restriction"}


def test_consent_page_lists_the_studies_scopes_unchecked():
    page = consent_page(
        action="/oauth/consent?request=x",
        csrf="c",
        scopes=["brain:studies:write", "brain:studies:read", "brain:health:read"],
        client_id="client",
        redirect_host="claude.ai",
    )
    assert 'value="brain:studies:read"' in page and "studies: ler" in page
    assert 'value="brain:studies:write"' in page and "studies: gravar (exige ler)" in page
    assert "checked" not in page
    assert page.index('value="brain:studies:read"') < page.index('value="brain:studies:write"')


# --- writes through the gateway with studies scopes only ---------------------------------


def test_add_entry_with_studies_scopes_writes_one_pending_commit(tmp_path):
    server, root, repo = _gateway(tmp_path)
    before = commit_count(repo)
    added = _add_lesson(server)
    assert added["review_status"] == "pending"
    assert added["source"].startswith("studies/sources/") and added["source"].endswith(".md")
    assert (root / added["source"]).is_file()
    assert commit_count(repo) == before + 1
    read, _text = _call(server, "read_entry", {"id": added["id"]}, STUDIES, jti="read")
    assert read["id"] == added["id"] and read["origin"] == LESSON_URL
    assert read["review_status"] == "pending"


def test_course_goes_to_its_own_folder(tmp_path):
    server, _root, _repo = _gateway(tmp_path)
    added = _add_lesson(server, event_type="course", title="Course index: fictional queues")
    assert added["source"].startswith("studies/courses/")


def test_studies_scopes_pass_the_gateway_door_but_write_alone_does_not(tmp_path):
    server, _root, _repo = _gateway(tmp_path)
    assert "add_entry" in _tools(server, STUDIES)
    response = _post(server, _rpc("tools/list"),
                     assertion("tools/list", scopes=["brain:studies:write"]))
    assert response.status_code == 403
    assert response.json() == {"error": "identity.insufficient_scope"}


def test_add_entry_description_lists_the_studies_types(tmp_path):
    server, _root, _repo = _gateway(tmp_path)
    description = _tools(server, STUDIES)["add_entry"]["description"]
    assert "studies: course, source" in description
    assert "health: encounter, exam, follow_up, medication_use, prescription" in description


# --- isolation: studies cannot reach health or training ----------------------------------


def test_studies_scopes_cannot_read_health_or_training(tmp_path):
    server, _root, _repo = _gateway(tmp_path)
    for record_id in (HEALTH_ID, TRAINING_ID):
        _s, text = _call(server, "read_entry", {"id": record_id}, READ_BOTH, jti=f"c-{record_id}")
        assert record_id in text and "not_found" not in text  # control
        _s, text = _call(server, "read_entry", {"id": record_id}, STUDIES, jti=f"s-{record_id}")
        assert "not_found" in text and record_id not in text
    for domain, event_type, marker in (
        ("health", "encounter", "enc-2026"), ("training", "restriction", "train-"),
    ):
        args = {"query": "", "domain": domain, "event_type": event_type}
        _s, text = _call(server, "search", args, READ_BOTH, jti=f"c-search-{domain}")
        assert marker in text  # control
        _s, text = _call(server, "search", args, STUDIES, jti=f"s-search-{domain}")
        assert marker not in text
    _s, text = _call(server, "search", {"query": "", "event_type": "encounter"}, STUDIES, jti="s-any")
    assert "enc-2026" not in text
    _s, text = _call(server, "open_items", {}, READ_BOTH, jti="c-open")
    assert VITAMIN in text  # control
    _s, text = _call(server, "open_items", {}, STUDIES, jti="s-open")
    assert VITAMIN not in text


def test_studies_scopes_cannot_write_health_or_training(tmp_path):
    server, _root, repo = _gateway(tmp_path)
    before = commit_count(repo)
    for jti, fields in (
        ("health", entry()),
        ("training", entry(domain="training", event_type="rule", title="Fictional rule")),
    ):
        _s, text = _call(server, "add_entry", fields, STUDIES, jti=f"add-{jti}")
        assert "insufficient_scope" in text
    _s, text = _call(server, "confirm_entry", {"id": PENDING_HEALTH_ID}, STUDIES, jti="confirm")
    assert "not_found" in text
    items = {"id": VITAMIN, "items": [{"text": "Fictional item", "kind": "other"}]}
    _s, text = _call(server, "track_items", items, STUDIES, jti="track")
    assert "not_found" in text
    _s, text = _call(server, "set_item_status", {"id": VITAMIN, "items": [1], "status": "done"},
                     STUDIES, jti="status")
    assert "not_found" in text
    assert commit_count(repo) == before
    # Control: the health scopes can write the same entry.
    structured, _text = _call(server, "add_entry", entry(), HEALTH_TRAINING, jti="add-control")
    assert structured.get("review_status") == "pending"
    assert commit_count(repo) == before + 1


def test_health_and_training_scopes_cannot_reach_studies(tmp_path):
    server, _root, repo = _gateway(tmp_path)
    added = _add_lesson(server)
    before = commit_count(repo)
    _s, text = _call(server, "read_entry", {"id": added["id"]}, HEALTH_TRAINING, jti="read")
    assert "not_found" in text and added["id"] not in text
    _s, text = _call(server, "search", {"query": "queues"}, HEALTH_TRAINING, jti="search")
    assert added["id"] not in text
    _s, text = _call(server, "search", {"query": "queues"}, STUDIES, jti="search-control")
    assert added["id"] in text  # control
    _s, text = _call(server, "add_entry", lesson(), HEALTH_TRAINING, jti="add")
    assert "insufficient_scope" in text
    _s, text = _call(server, "confirm_entry", {"id": added["id"]}, HEALTH_TRAINING, jti="confirm")
    assert "not_found" in text
    items = {"id": added["id"], "items": [{"text": "Fictional exercise", "kind": "other"}]}
    _s, text = _call(server, "track_items", items, HEALTH_TRAINING, jti="track")
    assert "not_found" in text
    assert commit_count(repo) == before


def test_studies_scopes_confirm_a_studies_record(tmp_path):
    server, _root, repo = _gateway(tmp_path)
    added = _add_lesson(server)
    before = commit_count(repo)
    structured, text = _call(server, "confirm_entry", {"id": added["id"]}, STUDIES, jti="confirm")
    assert structured.get("review_status") == "confirmed", text
    assert commit_count(repo) == before + 1


# --- tracking ----------------------------------------------------------------------------


def test_track_items_on_a_source_creates_a_studies_checklist(tmp_path):
    server, root, _repo = _gateway(tmp_path)
    added = _add_lesson(server)
    items = {
        "id": added["id"],
        "items": [
            {"text": "Fictional exercise: build a queue in memory", "kind": "other"},
            {"text": "Fictional exercise: add a retry with backoff", "kind": "other"},
        ],
    }
    structured, text = _call(server, "track_items", items, STUDIES, jti="track")
    assert "error" not in structured, text
    rel = f"studies/tracking/{added['id']}.md"
    assert (root / rel).is_file()
    assert not (root / "health" / "tracking" / f"{added['id']}.md").exists()
    _s, text = _call(server, "open_items", {}, STUDIES, jti="open")
    assert added["id"] in text and "build a queue in memory" in text
    assert VITAMIN not in text
    _s, text = _call(server, "open_items", {}, READ_BOTH, jti="open-other")
    assert added["id"] not in text
    structured, text = _call(
        server, "set_item_status", {"id": added["id"], "items": [1], "status": "done"},
        STUDIES, jti="done",
    )
    assert "error" not in structured, text
    _s, text = _call(server, "open_items", {}, STUDIES, jti="open-after")
    assert "build a queue in memory" not in text and "retry with backoff" in text


def test_course_is_not_trackable(tmp_path):
    server, root, repo = _gateway(tmp_path)
    added = _add_lesson(server, event_type="course", title="Course index: fictional queues")
    before = commit_count(repo)
    items = {"id": added["id"], "items": [{"text": "Fictional item", "kind": "other"}]}
    _s, text = _call(server, "track_items", items, STUDIES, jti="track")
    assert "untrackable_type" in text
    assert not (root / "studies" / "tracking").exists()
    assert commit_count(repo) == before


def test_add_entry_refuses_a_tracking_record_in_studies(tmp_path):
    server, _root, repo = _gateway(tmp_path)
    before = commit_count(repo)
    _s, text = _call(server, "add_entry", lesson(event_type="tracking"), STUDIES, jti="add")
    assert "unknown_event_type" in text
    assert commit_count(repo) == before


def test_a_material_url_over_the_source_limit_is_refused_not_cut(tmp_path):
    server, _root, repo = _gateway(tmp_path)
    before = commit_count(repo)
    long_url = "https://example.invalid/" + "a" * 200
    _s, text = _call(server, "add_entry", lesson(source=long_url), STUDIES, jti="add")
    assert "invalid_source" in text
    assert commit_count(repo) == before


# --- the deployment domain list still caps the caller ------------------------------------


def test_deployment_without_studies_refuses_studies_scopes(tmp_path):
    server, _root, repo = _gateway(tmp_path, ["health", "training"])
    before = commit_count(repo)
    _s, text = _call(server, "add_entry", lesson(), STUDIES, jti="add")
    assert "insufficient_scope" in text
    assert commit_count(repo) == before


def test_studies_only_deployment_hides_health_and_training(tmp_path):
    server, _root, repo = _gateway(tmp_path, ["studies"])
    added = _add_lesson(server)
    _s, text = _call(server, "read_entry", {"id": HEALTH_ID}, READ_BOTH + STUDIES, jti="health")
    assert "not_found" in text
    _s, text = _call(server, "read_entry", {"id": added["id"]}, STUDIES, jti="studies")
    assert added["id"] in text and "not_found" not in text
    before = commit_count(repo)
    _s, text = _call(server, "add_entry", entry(), HEALTH_TRAINING + STUDIES, jti="add-health")
    assert "insufficient_scope" in text
    assert commit_count(repo) == before
