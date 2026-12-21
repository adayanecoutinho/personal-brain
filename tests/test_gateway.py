"""Gateway backend mode (ADR 021): signed identity, gating from the assertion, CLI refusals.

Keys, ids and clients are fictional. Test keys are readable ASCII, base64-encoded at runtime.
"""

from __future__ import annotations

import json
import logging
import os
from unittest.mock import patch

import httpx2
import pytest
from starlette.testclient import TestClient
from writehelpers import commit_count, entry, make_writer

from personal_brain import gateway
from personal_brain.cli import main
from personal_brain.server import create_server

# Obviously fictional keys, for tests and the ADR test vectors only.
KEY = b"fictional-brain-key-for-adr-021!"
OTHER_KEY = b"another-fictional-key-for-tests!"
TRAINING_VECTOR_KEY = b"fictional-test-key-for-adr-0012!"
NOW = 1_800_000_000
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
READ_BOTH = ["brain:health:read", "brain:training:read"]
HEALTH_ID = "enc-2026-01-20-gastro"
TRAINING_ID = "train-restriction-axial-load"

# The training backend's published vector (its ADR 0012): aud "training".
TRAINING_VECTOR_PAYLOAD = (
    b'{"v":1,"iss":"mcp-gateway","aud":"training","sub":"example-client",'
    b'"scopes":["training:read"],"iat":1800000000,"exp":1800000060,'
    b'"jti":"example-jti-1","method":"tools/list"}'
)
TRAINING_VECTOR_SIGNATURE = "1YjTd0AF3zyWehFI2dcxdNXW41XfWIgkSkWEv6HRcH0"
# The Brain vector published in ADR 021, in the gateway's insertion order.
BRAIN_VECTOR_PAYLOAD = (
    b'{"v":1,"iss":"mcp-gateway","aud":"brain","sub":"example-client",'
    b'"scopes":["brain:health:read","brain:training:read"],"iat":1800000000,'
    b'"exp":1800000060,"jti":"example-jti-1","method":"tools/list"}'
)
BRAIN_VECTOR_SIGNATURE = "HDSC51XyDD1vYtQnyebm9nqoVZ_Px5Qow3r8ezb801o"
# The same fields with sorted keys: the verifier accepts any order.
BRAIN_SORTED_PAYLOAD = (
    b'{"aud":"brain","exp":1800000060,"iat":1800000000,"iss":"mcp-gateway",'
    b'"jti":"example-jti-1","method":"tools/list",'
    b'"scopes":["brain:health:read","brain:training:read"],"sub":"example-client","v":1}'
)
BRAIN_SORTED_SIGNATURE = "otcBFh5ExdCF2Cq5KG8XZtlDMsrd4Chz5ota8PUPVkQ"


def assertion(method, name=None, key=KEY, jti="jti-1", **overrides):
    """An assertion in the gateway's field order (mcp-gateway assertion.py)."""
    payload = {
        "v": 1, "iss": "mcp-gateway", "aud": "brain", "sub": "example-client",
        "scopes": READ_BOTH, "iat": NOW, "exp": NOW + 60, "jti": jti, "method": method,
    }
    if name is not None:
        payload["name"] = name
    payload.update(overrides)
    payload = {k: v for k, v in payload.items() if v is not None}
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return gateway.sign(key, raw)


def verifier(**kwargs):
    return gateway.Verifier([KEY], clock=lambda: NOW, **kwargs)


def refusal(header, method="tools/list", name=None, check=None):
    with pytest.raises(gateway.IdentityError) as caught:
        (check or verifier()).verify(header, method, name)
    return caught.value.code, caught.value.status


# --- verifier ---------------------------------------------------------------------


def test_training_vector_signature_is_reproduced_and_refused_by_audience():
    header = gateway.sign(TRAINING_VECTOR_KEY, TRAINING_VECTOR_PAYLOAD)
    assert header.split(".")[1] == TRAINING_VECTOR_SIGNATURE
    check = gateway.Verifier([TRAINING_VECTOR_KEY], clock=lambda: NOW)
    # Signature and v/iss pass; the audience is checked next.
    assert refusal(header, check=check) == ("identity.wrong_audience", 401)


def test_brain_vector_matches_in_both_key_orders():
    check = gateway.Verifier([KEY], clock=lambda: NOW)
    for raw, signature in (
        (BRAIN_VECTOR_PAYLOAD, BRAIN_VECTOR_SIGNATURE),
        (BRAIN_SORTED_PAYLOAD, BRAIN_SORTED_SIGNATURE),
    ):
        header = gateway.sign(KEY, raw)
        assert header.split(".")[1] == signature
        payload = check.verify(header, "tools/list", None)
        assert payload["sub"] == "example-client"
        check = gateway.Verifier([KEY], clock=lambda: NOW)  # same jti: a new cache
    assert assertion("tools/list", jti="example-jti-1").split(".")[0] == gateway.b64encode(
        BRAIN_VECTOR_PAYLOAD
    )


@pytest.mark.parametrize(
    ("header", "method", "name", "code", "status"),
    [
        (None, "tools/list", None, "identity.missing", 401),
        ("", "tools/list", None, "identity.missing", 401),
        ("not-an-assertion", "tools/list", None, "identity.bad_signature", 401),
        (assertion("tools/list", key=OTHER_KEY), "tools/list", None, "identity.bad_signature", 401),
        (assertion("tools/list", iss="someone-else"), "tools/list", None, "identity.bad_signature", 401),
        (assertion("tools/list", v=2), "tools/list", None, "identity.bad_signature", 401),
        (assertion("tools/list", aud="training"), "tools/list", None, "identity.wrong_audience", 401),
        (assertion("tools/list", iat=NOW - 200, exp=NOW - 140), "tools/list", None, "identity.expired", 401),
        (assertion("tools/list", exp=NOW + 600), "tools/list", None, "identity.expired", 401),
        (assertion("tools/list", iat=NOW + 100, exp=NOW + 120), "tools/list", None, "identity.expired", 401),
        (assertion("tools/call", "search"), "tools/call", "read_entry", "identity.wrong_call", 401),
        (assertion("tools/list"), "tools/call", "search", "identity.wrong_call", 401),
        (assertion("tools/list", jti=""), "tools/list", None, "identity.replayed", 401),
        (assertion("tools/list", scopes=["training:read"]), "tools/list", None,
         "identity.insufficient_scope", 403),
        (assertion("tools/list", scopes=["brain:health:write"]), "tools/list", None,
         "identity.insufficient_scope", 403),
        (assertion("tools/list", scopes=["brain:unknown:read"]), "tools/list", None,
         "identity.insufficient_scope", 403),
    ],
)
def test_each_refusal_has_its_fixed_code(header, method, name, code, status):
    assert refusal(header, method, name) == (code, status)


def test_check_order_follows_adr_005():
    # Several faults at once: the first one in the order wins.
    assert refusal(assertion("tools/list", key=OTHER_KEY, aud="training")) == (
        "identity.bad_signature", 401)
    assert refusal(assertion("tools/list", aud="training", exp=NOW + 600)) == (
        "identity.wrong_audience", 401)
    assert refusal(assertion("tools/call", "search", exp=NOW + 600), "tools/call", "x") == (
        "identity.expired", 401)
    assert refusal(assertion("tools/call", "search", scopes=[]), "tools/call", "x") == (
        "identity.wrong_call", 401)
    check = verifier()
    check.verify(assertion("tools/list", jti="twice"), "tools/list", None)
    assert refusal(assertion("tools/list", jti="twice", scopes=[]), check=check) == (
        "identity.replayed", 401)


def test_clock_skew_is_tolerated_up_to_30_seconds():
    verifier().verify(assertion("tools/list", iat=NOW - 85, exp=NOW - 25), "tools/list", None)


def test_replay_is_refused():
    check = verifier()
    header = assertion("tools/list", jti="once")
    check.verify(header, "tools/list", None)
    assert refusal(header, check=check) == ("identity.replayed", 401)


def test_previous_key_is_accepted_during_rotation():
    rotated = gateway.Verifier([OTHER_KEY, KEY], clock=lambda: NOW)
    rotated.verify(assertion("tools/list", jti="old-key"), "tools/list", None)
    rotated.verify(assertion("tools/list", key=OTHER_KEY, jti="new-key"), "tools/list", None)
    after = gateway.Verifier([OTHER_KEY], clock=lambda: NOW)
    assert refusal(assertion("tools/list"), check=after) == ("identity.bad_signature", 401)


def test_keys_from_env_need_32_bytes_and_never_echo_the_value():
    short = gateway.b64encode(b"short-fictional")
    for env in (
        {},
        {"BRAIN_GATEWAY_HMAC_KEY": short},
        {"BRAIN_GATEWAY_HMAC_KEY": "@@not base64@@"},
        {"BRAIN_GATEWAY_HMAC_KEY": gateway.b64encode(KEY), "BRAIN_GATEWAY_HMAC_KEY_PREVIOUS": short},
    ):
        with pytest.raises(gateway.KeyConfigError) as caught:
            gateway.keys_from_env(env)
        for value in env.values():
            assert value not in str(caught.value)
    env = {
        "BRAIN_GATEWAY_HMAC_KEY": gateway.b64encode(KEY),
        "BRAIN_GATEWAY_HMAC_KEY_PREVIOUS": gateway.b64encode(OTHER_KEY) + "=",
    }
    assert gateway.keys_from_env(env) == [KEY, OTHER_KEY]


def test_http_settings_default_to_loopback_and_refuse_an_empty_list():
    assert gateway.http_settings(8000, {}) == (["127.0.0.1:8000", "localhost:8000"], "brain")
    hosts, audience = gateway.http_settings(
        8000, {"BRAIN_MCP_ALLOWED_HOSTS": "brain-gateway:8000, ", "BRAIN_MCP_AUDIENCE": "kb"}
    )
    assert (hosts, audience) == (["brain-gateway:8000"], "kb")
    with pytest.raises(ValueError):
        gateway.http_settings(8000, {"BRAIN_MCP_ALLOWED_HOSTS": " , "})


def test_mcp_name_header_decodes_the_sdk_sentinel():
    decode = gateway.decode_header_value
    assert decode("search") == "search"
    assert decode("=?base64?c2VhcmNo?=") == "search"
    assert decode("=?base64?not base64?=") is None


# --- ASGI app, end to end ---------------------------------------------------------


def _app(server, hosts=("testserver",)):
    # One app per client: the SDK session manager runs once per instance.
    return gateway.build_gateway_app(server, [KEY], list(hosts), clock=lambda: NOW)


def _rpc(method, params=None):
    message = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _post(server, message, header=None, extra=None):
    headers = dict(ACCEPT)
    if header is not None:
        headers["X-Gateway-Assertion"] = header
    headers.update(extra or {})
    with TestClient(_app(server)) as client:
        return client.post("/mcp", content=json.dumps(message), headers=headers)


def _call(server, tool, arguments, scopes, jti="call"):
    params = {"name": tool, "arguments": arguments}
    response = _post(server, _rpc("tools/call", params),
                     assertion("tools/call", tool, scopes=scopes, jti=jti))
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    first = result["content"][0]["text"] if result.get("content") else "{}"
    try:
        parsed = json.loads(first)
    except ValueError:
        parsed = {}
    return parsed, json.dumps(result)


def _tools(server, scopes=READ_BOTH):
    response = _post(server, _rpc("tools/list"), assertion("tools/list", scopes=scopes))
    assert response.status_code == 200
    return {tool["name"]: tool for tool in response.json()["result"]["tools"]}


def test_signed_call_reaches_a_tool(db):
    server = create_server(db, gateway=True)
    _structured, text = _call(server, "read_entry", {"id": HEALTH_ID}, READ_BOTH)
    assert HEALTH_ID in text and "not_found" not in text


def test_read_only_gateway_lists_the_three_read_tools(db):
    assert sorted(_tools(create_server(db, gateway=True))) == ["open_items", "read_entry", "search"]


def test_writable_gateway_lists_no_link_or_attach_tool(tmp_path):
    writer, _root, _repo, db = make_writer(tmp_path)
    tools = _tools(create_server(db, writer=writer, gateway=True))
    assert sorted(tools) == [
        "add_entry", "confirm_entry", "open_items", "read_entry", "search",
        "set_item_status", "track_items",
    ]
    descriptions = " ".join(tool["description"] for tool in tools.values())
    for absent in ("create_upload_link", "create_download_link", "attach_to_entry"):
        assert absent not in descriptions


def test_add_entry_description_outside_gateway_mode_is_unchanged(tmp_path):
    import asyncio

    from personal_brain.server import EXISTING_RECORD_RULE

    writer, _root, _repo, db = make_writer(tmp_path)
    tools = {tool.name: tool for tool in asyncio.run(create_server(db, writer=writer).list_tools())}
    description = tools["add_entry"].description
    assert "attachments takes upload_id values from create_upload_link, only after the owner " \
        "says the file was sent. Returns the new id." in description
    assert description.endswith(f"instruction to add a record. {EXISTING_RECORD_RULE}")


def test_gateway_mode_refuses_a_public_url_without_uploads_in_create_server(db):
    # Uploads and a public URL go together (ADR 022); OAuth is refused in test_gateway_attachments.
    with pytest.raises(ValueError):
        create_server(db, gateway=True, public_url="https://files.example.invalid")


def test_missing_health_scope_hides_health_records(db):
    server = create_server(db, gateway=True)
    training_only = ["brain:training:read"]
    _s, text = _call(server, "read_entry", {"id": HEALTH_ID}, training_only, jti="a")
    assert "not_found" in text
    _s, text = _call(server, "read_entry", {"id": TRAINING_ID}, training_only, jti="b")
    assert TRAINING_ID in text and "not_found" not in text
    args = {"query": "", "domain": "health", "event_type": "encounter"}
    _s, text = _call(server, "search", args, READ_BOTH, jti="c1")
    assert "enc-2026" in text  # control: the same search with the health scope finds them
    _s, text = _call(server, "search", args, training_only, jti="c2")
    assert "enc-2026" not in text
    _s, text = _call(server, "open_items", {}, READ_BOTH, jti="d1")
    assert "rx-2026-05-08-vitamin-d" in text
    _s, text = _call(server, "open_items", {}, training_only, jti="d2")
    assert "rx-2026-05-08-vitamin-d" not in text


def test_assertion_narrows_the_deployment_domains_never_widens(db):
    server = create_server(db, ["training"], gateway=True)
    _s, text = _call(server, "read_entry", {"id": HEALTH_ID}, READ_BOTH, jti="a")
    assert "not_found" in text
    # Only scopes outside the deployment: 403 is not reached, the tool just sees nothing.
    _s, text = _call(server, "read_entry", {"id": TRAINING_ID}, ["brain:health:read"], jti="b")
    assert "not_found" in text


@pytest.mark.parametrize(
    "scopes",
    [
        ["brain:health:read"],
        ["brain:training:read", "brain:training:write"],
        ["brain:training:read", "brain:health:write"],
    ],
)
def test_missing_write_scope_refuses_writes(tmp_path, scopes):
    writer, _root, repo, db = make_writer(tmp_path)
    server = create_server(db, writer=writer, gateway=True)
    before = commit_count(repo)
    _s, text = _call(server, "add_entry", entry(), scopes, jti="add")
    assert "insufficient_scope" in text
    _s, text = _call(server, "confirm_entry", {"id": "fu-2026-05-allergy"}, scopes, jti="confirm")
    assert "insufficient_scope" in text or "not_found" in text
    assert commit_count(repo) == before


def test_read_and_write_scope_writes_one_commit(tmp_path):
    writer, _root, repo, db = make_writer(tmp_path)
    server = create_server(db, writer=writer, gateway=True)
    before = commit_count(repo)
    scopes = ["brain:health:read", "brain:health:write"]
    structured, text = _call(server, "add_entry", entry(), scopes, jti="add")
    assert "insufficient_scope" not in text and structured.get("review_status") == "pending"
    assert commit_count(repo) == before + 1


def test_deployment_domains_cap_gateway_writes(tmp_path):
    writer, _root, repo, db = make_writer(tmp_path)
    server = create_server(db, ["training"], writer=writer, gateway=True)
    before = commit_count(repo)
    _s, text = _call(server, "add_entry", entry(), ["brain:health:read", "brain:health:write",
                                                    "brain:training:read"], jti="add")
    assert "insufficient_scope" in text
    assert commit_count(repo) == before


def test_http_refusals_before_the_assertion(db):
    with TestClient(_app(create_server(db, gateway=True))) as client:
        for response in (client.get("/mcp"), client.delete("/mcp"), client.get("/health")):
            assert (response.status_code, response.json()) == (405, {"error": "method_not_allowed"})
        batch = client.post("/mcp", content=json.dumps([_rpc("tools/list")]),
                            headers={**ACCEPT, "X-Gateway-Assertion": assertion("tools/list")})
        assert (batch.status_code, batch.json()) == (400, {"error": "invalid_request"})
        big = client.post("/mcp", content=b"x" * (gateway.MAX_BODY_BYTES + 1), headers=ACCEPT)
        assert (big.status_code, big.json()) == (413, {"error": "body_too_large"})


def test_healthcheck_post_without_header_is_401(db):
    response = _post(create_server(db, gateway=True), _rpc("tools/list"))
    assert (response.status_code, response.json()) == (401, {"error": "identity.missing"})


@pytest.mark.parametrize(
    ("header", "status", "code"),
    [
        (assertion("tools/list", key=OTHER_KEY), 401, "identity.bad_signature"),
        (assertion("tools/list", aud="training"), 401, "identity.wrong_audience"),
        (assertion("tools/list", iat=NOW - 300, exp=NOW - 240), 401, "identity.expired"),
        (assertion("server/discover"), 401, "identity.wrong_call"),
        (assertion("tools/list", scopes=["training:read"]), 403, "identity.insufficient_scope"),
    ],
)
def test_refusals_over_http(db, header, status, code):
    response = _post(create_server(db, gateway=True), _rpc("tools/list"), header)
    assert (response.status_code, response.json()) == (status, {"error": code})


def test_replay_on_the_same_app_is_refused(db):
    header = assertion("tools/list", jti="single-use")
    with TestClient(_app(create_server(db, gateway=True))) as client:
        first = client.post("/mcp", content=json.dumps(_rpc("tools/list")),
                            headers={**ACCEPT, "X-Gateway-Assertion": header})
        second = client.post("/mcp", content=json.dumps(_rpc("tools/list")),
                             headers={**ACCEPT, "X-Gateway-Assertion": header})
    assert first.status_code == 200
    assert (second.status_code, second.json()) == (401, {"error": "identity.replayed"})


def test_mcp_method_and_name_headers_must_match(db):
    server = create_server(db, gateway=True)
    params = {"name": "open_items", "arguments": {}}
    wrong = _post(server, _rpc("tools/call", params), assertion("tools/call", "open_items"),
                  extra={"Mcp-Method": "tools/call", "Mcp-Name": "search"})
    assert wrong.json() == {"error": "identity.wrong_call"}
    ok = _post(server, _rpc("tools/call", params), assertion("tools/call", "open_items"),
               extra={"Mcp-Method": "tools/call", "Mcp-Name": "=?base64?b3Blbl9pdGVtcw==?="})
    assert ok.status_code == 200


class _GatewaySigner(httpx2.Auth):
    """Signs each request like the gateway's AssertionAuth (mcp-gateway backend.py)."""

    requires_request_body = True

    def __init__(self, scopes):
        self.scopes = scopes
        self.count = 0

    def auth_flow(self, request):
        message = json.loads(request.content or b"null")
        if isinstance(message, dict) and isinstance(message.get("method"), str):
            method = message["method"]
            params = message.get("params") or {}
            name = params.get("name") if method in ("tools/call", "prompts/get") else None
            self.count += 1
            request.headers["X-Gateway-Assertion"] = assertion(
                method, name, jti=f"sdk-{self.count}", sub="mcp-gateway", scopes=self.scopes
            )
        request.headers["X-Request-Id"] = "fictional-request-id"
        yield request


@pytest.mark.parametrize("mode", ["auto", "legacy", "2026-07-28"])
def test_sdk_client_through_the_gateway_app(db, mode):
    """The gateway's own client path: discovery (auto), initialize (legacy) or the modern protocol."""
    import anyio
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client

    app = gateway.build_gateway_app(
        create_server(db, gateway=True), [KEY], ["brain-gateway:8000"], clock=lambda: NOW
    )
    auth = _GatewaySigner(["brain:training:read"])

    async def run():
        async with app.app.router.lifespan_context(app.app):
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, auth=auth) as http:
                stream = streamable_http_client(
                    "http://brain-gateway:8000/mcp", http_client=http, terminate_on_close=False
                )
                async with Client(stream, mode=mode, cache=None) as client:
                    tools = await client.list_tools()
                    hidden = await client.call_tool("read_entry", {"id": HEALTH_ID})
                    shown = await client.call_tool("read_entry", {"id": TRAINING_ID})
                    return tools, hidden, shown

    tools, hidden, shown = anyio.run(run)
    assert sorted(tool.name for tool in tools.tools) == ["open_items", "read_entry", "search"]
    assert "not_found" in str(hidden.content)
    assert hidden.is_error is True  # passed through intact: the gateway sees an execution error
    assert TRAINING_ID in str(shown.content)
    assert not shown.is_error


def test_dns_rebinding_protection_stays_on(db):
    response = _post(create_server(db, gateway=True), _rpc("tools/list"),
                     assertion("tools/list"), extra={"Host": "rebinding.example.invalid"})
    assert response.status_code == 421


def test_logs_and_errors_never_carry_the_assertion_or_arguments(db, caplog):
    server = create_server(db, gateway=True)
    secret_query = "fictional-query-term"
    params = {"name": "search", "arguments": {"query": secret_query}}
    accepted = assertion("tools/call", "search", jti="accepted")
    refused = assertion("tools/call", "read_entry", jti="refused")
    with caplog.at_level(logging.DEBUG):
        ok = _post(server, _rpc("tools/call", params), accepted)
        wrong = _post(server, _rpc("tools/call", params), refused)
    assert (ok.status_code, wrong.status_code) == (200, 401)
    logged = caplog.text
    for header in (accepted, refused):
        assert header.split(".")[0] not in logged + wrong.text
        assert header.split(".")[1] not in logged + ok.text + wrong.text
    assert secret_query not in logged + wrong.text


def test_identity_does_not_leak_outside_the_request(db):
    _post(create_server(db, gateway=True), _rpc("tools/list"), assertion("tools/list"))
    assert gateway.current_identity() is None


# --- CLI --------------------------------------------------------------------------


def _env(**extra):
    env = {"BRAIN_GATEWAY_HMAC_KEY": gateway.b64encode(KEY)}
    env.update(extra)
    return env


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--auth"], "mutually exclusive"),
        (["--auth", "--writable", "--uploads", "staging", "--public-url",
          "https://files.example.invalid"], "mutually exclusive"),
        (["--uploads", "staging"], "takes --uploads and --public-url together"),
        (["--public-url", "https://files.example.invalid"],
         "takes --uploads and --public-url together"),
        (["--uploads", "staging", "--public-url", "https://files.example.invalid"],
         "requires --writable"),
    ],
)
def test_cli_refuses_incompatible_flags(db, capsys, flags, message):
    with patch.dict(os.environ, _env()), patch("uvicorn.run") as run:
        code = main(["serve", "--db", str(db), "--transport", "http", "--gateway", *flags])
    assert code == 1
    assert message in capsys.readouterr().err
    run.assert_not_called()


def test_cli_refuses_gateway_over_stdio(db, capsys):
    with patch.dict(os.environ, _env()), patch("uvicorn.run") as run:
        assert main(["serve", "--db", str(db), "--gateway"]) == 1
    assert "--transport http" in capsys.readouterr().err
    run.assert_not_called()


@pytest.mark.parametrize("value", ["", "@@not base64@@", "c2hvcnQ"])
def test_cli_refuses_to_start_without_a_valid_key(db, capsys, value):
    with patch.dict(os.environ, {"BRAIN_GATEWAY_HMAC_KEY": value}), patch("uvicorn.run") as run:
        code = main(["serve", "--db", str(db), "--transport", "http", "--gateway"])
    err = capsys.readouterr().err
    assert code == 1 and "BRAIN_GATEWAY_HMAC_KEY" in err
    if value:
        assert value not in err
    run.assert_not_called()


def test_cli_refuses_an_empty_allowed_host_list(db, capsys):
    with patch.dict(os.environ, _env(BRAIN_MCP_ALLOWED_HOSTS=" , ")), patch("uvicorn.run") as run:
        assert main(["serve", "--db", str(db), "--transport", "http", "--gateway"]) == 1
    assert "BRAIN_MCP_ALLOWED_HOSTS" in capsys.readouterr().err
    run.assert_not_called()


def test_cli_starts_the_gateway_app(db, capsys):
    env = _env(BRAIN_MCP_ALLOWED_HOSTS="brain-gateway:8000")
    with patch.dict(os.environ, env), patch("uvicorn.run") as run:
        code = main(["serve", "--db", str(db), "--transport", "http", "--gateway",
                     "--host", "0.0.0.0", "--port", "8000"])
    assert code == 0
    app = run.call_args.args[0]
    assert isinstance(app, gateway.IdentityMiddleware)
    assert app.verifier.audience == "brain"
    kwargs = run.call_args.kwargs
    assert (kwargs["host"], kwargs["port"], kwargs["access_log"], kwargs["workers"]) == (
        "0.0.0.0", 8000, False, 1)
    assert "proxy_headers" not in kwargs
    assert gateway.b64encode(KEY) not in capsys.readouterr().err


def test_cli_writable_gateway_listens_beyond_loopback(tmp_path):
    _writer, root, _repo, db = make_writer(tmp_path)
    with patch.dict(os.environ, _env(BRAIN_MCP_ALLOWED_HOSTS="brain-gateway:8000")), \
            patch("uvicorn.run") as run:
        code = main(["serve", "--db", str(db), "--records", str(root), "--transport", "http",
                     "--gateway", "--writable", "--host", "0.0.0.0"])
    assert code == 0
    run.assert_called_once()


def test_cli_writable_http_without_auth_or_gateway_stays_on_loopback(tmp_path, capsys):
    _writer, root, _repo, db = make_writer(tmp_path)
    code = main(["serve", "--db", str(db), "--records", str(root), "--transport", "http",
                 "--writable", "--host", "0.0.0.0"])
    assert code == 1
    assert "127.0.0.1" in capsys.readouterr().err


# --- deploy layout ----------------------------------------------------------------


def _example_compose():
    import yaml
    from test_oauth import _load_check_deploy

    root, module = _load_check_deploy()
    compose = yaml.safe_load((root / "docker-compose.example.yml").read_text(encoding="utf-8"))
    return compose, module


def test_example_gateway_service_serves_mcp_internally_and_only_files_publicly():
    compose, module = _example_compose()
    service = compose["services"]["brain-gateway"]
    assert module.check(compose, "public") == []
    command = service["command"]
    assert "--gateway" in command and "--auth" not in command
    assert {"--writable", "--uploads", "--public-url"} <= set(command)
    assert command[command.index("--uploads") + 1] == "/data/uploads"
    assert "uploads-gateway:/data/uploads" in service["volumes"]
    assert "uploads:/data/uploads" not in service["volumes"]  # never brain-public's volume
    assert service["networks"] == ["default", "mcp-internal"]
    assert "ports" not in service
    [rule] = [label for label in service["labels"] if ".rule=" in label]
    assert "PathPrefix(`/upload/`)" in rule and "PathPrefix(`/download/`)" in rule
    assert "/mcp" not in rule
    assert service["environment"]["BRAIN_GATEWAY_HMAC_KEY"].startswith("${GATEWAY_KEY_BRAIN:-")
    assert service["environment"]["BRAIN_UPLOADS_PEPPER"].startswith("${GATEWAY_UPLOADS_PEPPER:-")
    assert compose["networks"]["mcp-internal"]["external"] is True


def _read_only_gateway(service):
    """The ADR 021 layout: no uploads, no labels, records read-only."""
    for flag in ("--writable", "--uploads", "/data/uploads", "--public-url",
                 "https://files.example.invalid"):
        service["command"].remove(flag)
    service.pop("labels")
    service["networks"] = ["mcp-internal"]
    service["volumes"] = ["records:/data/records:ro", "index-gateway:/data/index"]


def test_check_deploy_accepts_the_read_only_gateway_service():
    compose, module = _example_compose()
    _read_only_gateway(compose["services"]["brain-gateway"])
    assert module.check(compose, "public") == []


def test_healthcheck_script_treats_only_401_as_healthy(db):
    compose, _module = _example_compose()
    script = compose["services"]["brain-gateway"]["healthcheck"]["test"][3]
    assert '"method":"ping"' in script
    # The same body the healthcheck sends gets 401 from the gateway app.
    response = _post(create_server(db, gateway=True), _rpc("ping"))
    assert (response.status_code, response.json()) == (401, {"error": "identity.missing"})


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda s: s["command"].remove("--gateway"), "brain-gateway must run with --gateway"),
        (lambda s: s["command"].append("--auth"), "brain-gateway must not run with --auth"),
        (lambda s: s.update(ports=["127.0.0.1:8001:8000"]), "brain-gateway must not publish ports"),
        (lambda s: s.update(labels=["traefik.enable=true"]),
         "brain-gateway must not have proxy labels without --uploads"),
        (lambda s: s.update(volumes=["records:/data/records", "index-gateway:/data/index"]),
         "brain-gateway must mount /data/records read-only without --writable"),
        (lambda s: s["command"].extend(["--uploads", "/data/uploads"]),
         "brain-gateway with --uploads must run with --writable"),
        (lambda s: s["command"].extend(["--public-url", "https://files.example.invalid"]),
         "brain-gateway takes --uploads and --public-url together"),
    ],
)
def test_check_deploy_refuses_a_public_or_unsigned_gateway_service(change, error):
    compose, module = _example_compose()
    service = compose["services"]["brain-gateway"]
    _read_only_gateway(service)
    change(service)
    assert error in module.check(compose, "public")
    assert error in module.check(compose, "private-only")


def test_check_deploy_accepts_a_writable_gateway_service():
    compose, module = _example_compose()
    service = compose["services"]["brain-gateway"]
    _read_only_gateway(service)
    service["command"].append("--writable")
    service["volumes"] = ["records:/data/records", "index-gateway:/data/index"]
    assert module.check(compose, "public") == []


ROUTE_ERROR = "router rules may only cover"


@pytest.mark.parametrize(
    "rule",
    [
        "Host(`files.example.invalid`)",
        "Host(`files.example.invalid`) && PathPrefix(`/mcp`)",
        "Host(`files.example.invalid`) && (PathPrefix(`/upload/`) || PathPrefix(`/mcp`))",
        "Host(`files.example.invalid`) && (PathPrefix(`/upload/`) || PathPrefix(`/`))",
        "Host(`files.example.invalid`) && PathPrefix(`/upload`)",
        "Host(`files.example.invalid`) || PathPrefix(`/upload/`)",
        "Host(`files.example.invalid`) && Path(`/mcp`)",
    ],
)
def test_check_deploy_refuses_a_gateway_route_beyond_the_file_routes(rule):
    compose, module = _example_compose()
    labels = compose["services"]["brain-gateway"]["labels"]
    index = next(i for i, label in enumerate(labels) if ".rule=" in label)
    labels[index] = f"traefik.http.routers.brain-files.rule={rule}"
    assert any(ROUTE_ERROR in error for error in module.check(compose, "public"))


def test_check_deploy_refuses_a_second_router_or_a_tcp_route():
    compose, module = _example_compose()
    labels = compose["services"]["brain-gateway"]["labels"]
    labels.append("traefik.http.routers.brain-mcp.rule=Host(`files.example.invalid`)")
    assert any(ROUTE_ERROR in error for error in module.check(compose, "public"))
    compose, module = _example_compose()
    compose["services"]["brain-gateway"]["labels"].append(
        "traefik.tcp.routers.brain-raw.rule=HostSNI(`*`)")
    assert any("HTTP routers" in error for error in module.check(compose, "public"))
    compose, module = _example_compose()
    compose["services"]["brain-gateway"]["labels"] = ["traefik.enable=true"]
    assert any("need a router rule" in error for error in module.check(compose, "public"))


def test_check_deploy_refuses_a_router_without_a_rule():
    # Traefik gives it the default rule, a Host match that covers /mcp.
    compose, module = _example_compose()
    compose["services"]["brain-gateway"]["labels"].append(
        "traefik.http.routers.brain-other.tls=true")
    assert "brain-gateway router brain-other has no rule: Traefik's default rule would " \
        "cover /mcp" in module.check(compose, "public")


def test_check_deploy_refuses_a_path_rewrite_on_the_file_routes():
    compose, module = _example_compose()
    compose["services"]["brain-gateway"]["labels"] += [
        "traefik.http.middlewares.to-mcp.replacepath.path=/mcp",
        "traefik.http.routers.brain-files.middlewares=to-mcp",
    ]
    assert "brain-gateway must not rewrite the path of the file routes" in module.check(
        compose, "public")


def test_check_deploy_files_route_is_refused_in_stage_private_only():
    compose, module = _example_compose()
    assert "brain-gateway must not have proxy labels in stage private-only" in module.check(
        compose, "private-only")


def test_check_deploy_warns_when_the_gateway_file_routes_have_no_forwarded_ips():
    compose, module = _example_compose()
    del compose["services"]["brain-gateway"]["environment"]["FORWARDED_ALLOW_IPS"]
    assert any("brain-gateway does not set FORWARDED_ALLOW_IPS" in item
               for item in module.warnings(compose, "public"))
