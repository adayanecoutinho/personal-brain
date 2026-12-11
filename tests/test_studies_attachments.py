"""Attachments of the studies domain through the gateway (ADR 022 and ADR 023).

The three attachment tools gate by domain like every other tool: studies scopes reach
studies originals only, and health or training scopes never reach them. Fictional data.
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient
from test_gateway import HEALTH_ID
from test_gateway_attachments import FILES_URL, PDF, Setup
from writehelpers import commit_count, entry

STUDIES = ["brain:studies:read", "brain:studies:write"]
HEALTH_TRAINING = [
    "brain:health:read", "brain:health:write", "brain:training:read", "brain:training:write",
]


def lesson(**overrides) -> dict:
    fields = {
        "domain": "studies",
        "event_type": "source",
        "date": "2026-11-03",
        "title": "Lesson 2: fictional slides on retries",
        "body": "Fictional slides from a fictional course.",
        "source": "https://example.invalid/fictional-course/lesson-2",
    }
    fields.update(overrides)
    return fields


@pytest.fixture
def setup(tmp_path):
    return Setup(tmp_path)


@pytest.fixture(autouse=True)
def _no_global_ref_key():
    from unittest.mock import patch

    with patch("personal_brain.events.set_ref_key") as set_ref_key:
        yield set_ref_key


def _lesson_with_original(setup, client):
    link = setup.call(client, "create_upload_link", {"domain": "studies"}, STUDIES)
    assert link["url"].startswith(f"{FILES_URL}/upload/")
    setup.upload(client, link["url"])
    return setup.call(client, "add_entry", {**lesson(), "attachments": [link["upload_id"]]},
                      STUDIES)


def test_studies_scopes_upload_add_and_download_a_studies_original(setup):
    with TestClient(setup.app()) as client:
        before = commit_count(setup.repo)
        result = _lesson_with_original(setup, client)
        assert result["review_status"] == "pending"
        [name] = result["attachments"]
        changed = setup.repo.run("show", "--name-only", "--format=", "HEAD").splitlines()
        assert sorted(changed) == sorted([result["source"], f"studies/attachments/{name}"])
        assert commit_count(setup.repo) == before + 1
        download = setup.call(client, "create_download_link",
                              {"id": result["id"], "name": name}, ["brain:studies:read"])
        response = client.get(download["url"].removeprefix(FILES_URL))
    assert response.status_code == 200 and response.content == PDF
    assert (setup.root / "studies" / "attachments" / name).read_bytes() == PDF


def test_studies_scopes_attach_to_an_existing_studies_record(setup):
    with TestClient(setup.app()) as client:
        added = setup.call(client, "add_entry", lesson(), STUDIES)
        link = setup.call(client, "create_upload_link", {"domain": "studies"}, STUDIES)
        setup.upload(client, link["url"])
        before = commit_count(setup.repo)
        result = setup.call(client, "attach_to_entry",
                            {"id": added["id"], "attachments": [link["upload_id"]]}, STUDIES)
    assert "error" not in result, result
    assert commit_count(setup.repo) == before + 1


def test_studies_scopes_cannot_reach_health_originals(setup):
    with TestClient(setup.app()) as client:
        # Control: a health original, made with the health scopes.
        link = setup.call(client, "create_upload_link", {"domain": "health"})
        setup.upload(client, link["url"])
        health = setup.call(client, "add_entry", {**entry(), "attachments": [link["upload_id"]]})
        args = {"id": health["id"], "name": health["attachments"][0]}
        assert "url" in setup.call(client, "create_download_link", args, ["brain:health:read"])

        assert setup.call(client, "create_upload_link", {"domain": "health"}, STUDIES) == {
            "error": "insufficient_scope"}
        assert setup.call(client, "create_upload_link", {"domain": "training"}, STUDIES) == {
            "error": "insufficient_scope"}
        assert setup.call(client, "create_download_link", args, STUDIES) == {"error": "not_found"}
        studies_link = setup.call(client, "create_upload_link", {"domain": "studies"}, STUDIES)
        setup.upload(client, studies_link["url"])
        before = commit_count(setup.repo)
        result = setup.call(client, "attach_to_entry",
                            {"id": HEALTH_ID, "attachments": [studies_link["upload_id"]]}, STUDIES)
        assert result == {"error": "not_found"}
    assert commit_count(setup.repo) == before


def test_health_and_training_scopes_cannot_reach_studies_originals(setup):
    with TestClient(setup.app()) as client:
        studies = _lesson_with_original(setup, client)
        args = {"id": studies["id"], "name": studies["attachments"][0]}
        assert setup.call(client, "create_download_link", args, HEALTH_TRAINING) == {
            "error": "not_found"}
        assert setup.call(client, "create_upload_link", {"domain": "studies"},
                          HEALTH_TRAINING) == {"error": "insufficient_scope"}
        link = setup.call(client, "create_upload_link", {"domain": "health"})
        setup.upload(client, link["url"])
        before = commit_count(setup.repo)
        result = setup.call(client, "attach_to_entry",
                            {"id": studies["id"], "attachments": [link["upload_id"]]},
                            HEALTH_TRAINING)
        assert result == {"error": "not_found"}
    assert commit_count(setup.repo) == before
