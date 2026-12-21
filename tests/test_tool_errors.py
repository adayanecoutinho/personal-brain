"""Tool failures are MCP execution errors: `isError: true` with the same `{"error": <code>}` body.

The error codes are unchanged, so evals, prompts and the gateway read the same text.
Fictional records and ids only.
"""

from __future__ import annotations

import asyncio
import json

import anyio
import httpx2
import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from writehelpers import ALLOWED_ID, PEPPER, auth_server, entry, make_writer

from personal_brain.server import create_server
from personal_brain.uploads import UploadStore

TRAINING_ID = "train-restriction-axial-load"


def _call(server, tool, args, scopes=None):
    """Call a tool, as the owner's token when `scopes` is given."""
    reset = None
    if scopes is not None:
        token = AccessToken(token="t", client_id="c", scopes=list(scopes), subject=str(ALLOWED_ID))
        reset = auth_context_var.set(AuthenticatedUser(token))
    try:
        return asyncio.run(server.call_tool(tool, args))
    finally:
        if reset is not None:
            auth_context_var.reset(reset)


def _body(result) -> dict:
    return json.loads(result.content[0].text)


def test_read_entry_not_found_is_an_error_with_the_same_body(db):
    result = _call(create_server(db), "read_entry", {"id": "does-not-exist"})
    assert result.is_error is True
    assert _body(result) == {"error": "not_found"}
    assert result.structured_content is None  # read_entry publishes no output schema


def test_out_of_scope_and_missing_stay_identical(db):
    """ADR 011: a record outside the scope looks exactly like a missing one, isError included."""
    server = create_server(db, allowed_domains=["training"])
    hidden = _call(server, "read_entry", {"id": "exam-2026-04-02-blood"})
    missing = _call(server, "read_entry", {"id": "does-not-exist"})
    assert hidden.model_dump() == missing.model_dump()


def test_invalid_filter_keeps_the_wrapped_structured_content(db):
    result = _call(create_server(db), "search", {"date_from": "yesterday"})
    assert result.is_error is True
    assert _body(result)["error"] == "invalid_filter"
    assert result.structured_content == {"result": _body(result)}


def test_open_items_with_an_invalid_date_is_an_error(db):
    result = _call(create_server(db), "open_items", {"before": "yesterday"})
    assert result.is_error is True
    assert _body(result) == {"error": "invalid_date"}


def test_successful_calls_are_not_errors(db):
    server = create_server(db)
    assert not _call(server, "search", {"query": "fictional"}).is_error
    assert not _call(server, "read_entry", {"id": TRAINING_ID}).is_error
    assert not _call(server, "open_items", {}).is_error


def test_write_tool_failures_are_errors(tmp_path):
    writer, _root, _repo, db = make_writer(tmp_path)
    server = create_server(db, writer=writer)
    refused = _call(server, "add_entry", entry(date="sometime"))
    assert refused.is_error is True
    assert _body(refused) == {"error": "invalid_date"}
    missing = _call(server, "confirm_entry", {"id": "fu-2020-01-01-nothing-zzzz"})
    assert (missing.is_error, _body(missing)) == (True, {"error": "not_found"})
    added = _call(server, "add_entry", entry())
    assert not added.is_error and _body(added)["review_status"] == "pending"


def test_scope_refusals_on_link_tools_are_errors(tmp_path):
    uploads = UploadStore(tmp_path / "uploads", PEPPER)
    server, *_ = auth_server(tmp_path, uploads=uploads)
    read_only = ("brain:health:read",)
    upload = _call(server, "create_upload_link", {"domain": "health"}, read_only)
    assert (upload.is_error, _body(upload)) == (True, {"error": "insufficient_scope"})
    download = _call(
        server, "create_download_link", {"id": "does-not-exist", "name": "x.pdf"}, read_only
    )
    assert (download.is_error, _body(download)) == (True, {"error": "not_found"})


@pytest.mark.parametrize("mode", ["legacy", "2026-07-28"])
def test_is_error_reaches_an_sdk_client_in_both_eras(db, mode):
    """Over Streamable HTTP, `initialize` (legacy) or the 2026-07-28 protocol."""
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client

    app = create_server(db).streamable_http_app()

    async def run():
        async with app.router.lifespan_context(app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport) as http:
                stream = streamable_http_client(
                    "http://127.0.0.1:8000/mcp", http_client=http, terminate_on_close=False
                )
                async with Client(stream, mode=mode, cache=None) as client:
                    missing = await client.call_tool("read_entry", {"id": "does-not-exist"})
                    found = await client.call_tool("read_entry", {"id": TRAINING_ID})
                    return client.protocol_version, missing, found

    version, missing, found = anyio.run(run)
    assert (version == "2026-07-28") == (mode == "2026-07-28")
    assert missing.is_error is True
    assert json.loads(missing.content[0].text) == {"error": "not_found"}
    assert not found.is_error
