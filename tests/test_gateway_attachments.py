"""Attachments through the gateway (ADR 022): the three tools and the file routes.

The MCP side is signed with the gateway assertion; the file routes take only their
short-lived token. Keys, subjects, hosts and records are fictional.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient
from test_gateway import ACCEPT, HEALTH_ID, KEY, NOW, assertion
from writehelpers import PEPPER, commit_count, entry, make_writer

from personal_brain import gateway
from personal_brain.cli import main
from personal_brain.server import create_server
from personal_brain.uploads import UploadStore

FILES_URL = "https://files.example.invalid"
PDF = b"%PDF-1.4\n% fictional original\n%%EOF\n"
HEALTH_WRITE = ["brain:health:read", "brain:health:write"]
SUB = "example-client"
OTHER_SUB = "another-example-client"
LINK_TOOLS = ("attach_to_entry", "create_download_link", "create_upload_link")


class Setup:
    """A writable gateway server with uploads, its files app and a fresh app per client."""

    def __init__(self, tmp_path):
        self.uploads = UploadStore(tmp_path / "uploads", PEPPER)
        self.writer, self.root, self.repo, self.db = make_writer(tmp_path, uploads=self.uploads)
        self.server = create_server(
            self.db, writer=self.writer, uploads=self.uploads, public_url=FILES_URL, gateway=True
        )
        self.files_app = gateway.build_files_app(self.uploads, self.root)
        self._jti = 0

    def app(self, hosts=("testserver",)):
        return gateway.build_gateway_app(
            self.server, [KEY], list(hosts), clock=lambda: NOW, files_app=self.files_app
        )

    def jti(self):
        self._jti += 1
        return f"jti-{self._jti}"

    def rpc(self, client, method, params=None, scopes=HEALTH_WRITE, sub=SUB):
        message = {"jsonrpc": "2.0", "id": 1, "method": method}
        if params is not None:
            message["params"] = params
        name = params.get("name") if params else None
        header = assertion(method, name, scopes=scopes, sub=sub, jti=self.jti())
        return client.post("/mcp", content=json.dumps(message),
                           headers={**ACCEPT, "X-Gateway-Assertion": header})

    def call(self, client, tool, arguments, scopes=HEALTH_WRITE, sub=SUB):
        response = self.rpc(client, "tools/call", {"name": tool, "arguments": arguments},
                            scopes, sub)
        assert response.status_code == 200, response.text
        return json.loads(response.json()["result"]["content"][0]["text"])

    def upload(self, client, url, data=PDF):
        assert url.startswith(f"{FILES_URL}/upload/")
        return client.post(url.removeprefix(FILES_URL),
                           files={"file": ("fictional-original.pdf", data, "application/pdf")},
                           follow_redirects=False)


@pytest.fixture
def setup(tmp_path):
    return Setup(tmp_path)


@pytest.fixture(autouse=True)
def _no_global_ref_key():
    # serve sets the log ref key, a module global; keep it out of the other tests.
    with patch("personal_brain.events.set_ref_key") as set_ref_key:
        yield set_ref_key


# --- tools --------------------------------------------------------------------------


def test_tools_list_with_uploads_has_the_three_attachment_tools(setup):
    with TestClient(setup.app()) as client:
        response = setup.rpc(client, "tools/list")
    tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
    assert set(LINK_TOOLS) <= set(tools)
    assert "create_upload_link" in tools["add_entry"]["description"]


def test_without_uploads_the_three_tools_stay_absent(tmp_path):
    writer, _root, _repo, db = make_writer(tmp_path)
    server = create_server(db, writer=writer, gateway=True)
    app = gateway.build_gateway_app(server, [KEY], ["testserver"], clock=lambda: NOW)
    assert isinstance(app, gateway.IdentityMiddleware)  # no file paths at all
    with TestClient(app) as client:
        response = client.post(
            "/mcp", content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            headers={**ACCEPT, "X-Gateway-Assertion": assertion("tools/list")})
        names = {tool["name"] for tool in response.json()["result"]["tools"]}
        assert not names & set(LINK_TOOLS)
        assert client.get("/upload/done").status_code == 405  # the identity check answers


def test_gateway_mode_still_refuses_oauth_in_create_server(setup):
    with pytest.raises(ValueError):
        create_server(setup.db, auth_provider=object(), gateway=True)
    with pytest.raises(ValueError):
        create_server(setup.db, writer=setup.writer, uploads=setup.uploads, gateway=True)


# --- upload, claim, attach ------------------------------------------------------------


def test_upload_then_add_entry_lands_record_and_file_in_one_commit(setup):
    with TestClient(setup.app()) as client:
        link = setup.call(client, "create_upload_link", {"domain": "health"})
        page = client.get(link["url"].removeprefix(FILES_URL))  # no assertion header
        assert page.status_code == 200 and "<form" in page.text
        posted = setup.upload(client, link["url"])
        assert (posted.status_code, posted.headers["location"]) == (303, "/upload/done")
        assert client.get("/upload/done").status_code == 200
        before = commit_count(setup.repo)
        result = setup.call(client, "add_entry", {**entry(), "attachments": [link["upload_id"]]})
    assert commit_count(setup.repo) == before + 1
    [name] = result["attachments"]
    changed = setup.repo.run("show", "--name-only", "--format=", "HEAD").splitlines()
    assert sorted(changed) == sorted([result["source"], f"health/attachments/{name}"])
    assert (setup.root / "health" / "attachments" / name).read_bytes() == PDF


def test_attach_to_entry_through_the_gateway(setup):
    with TestClient(setup.app()) as client:
        link = setup.call(client, "create_upload_link", {"domain": "health"})
        assert setup.upload(client, link["url"]).status_code == 303
        before = commit_count(setup.repo)
        result = setup.call(client, "attach_to_entry",
                            {"id": HEALTH_ID, "attachments": [link["upload_id"]]})
    assert "error" not in result and len(result["attachments"]) == 1
    assert commit_count(setup.repo) == before + 1
    assert setup.repo.run("log", "-1", "--format=%s") == f"attach {HEALTH_ID}"


def test_another_sub_cannot_claim_the_upload(setup):
    with TestClient(setup.app()) as client:
        link = setup.call(client, "create_upload_link", {"domain": "health"})
        setup.upload(client, link["url"])
        before = commit_count(setup.repo)
        claim = {**entry(), "attachments": [link["upload_id"]]}
        assert setup.call(client, "add_entry", claim, sub=OTHER_SUB) == {
            "error": "upload_not_received"}
        attach = {"id": HEALTH_ID, "attachments": [link["upload_id"]]}
        assert setup.call(client, "attach_to_entry", attach, sub=OTHER_SUB) == {
            "error": "upload_not_received"}
        assert commit_count(setup.repo) == before
        # The subject that created the link still can.
        assert "error" not in setup.call(client, "add_entry", claim)
    assert commit_count(setup.repo) == before + 1


def test_an_assertion_without_sub_gets_no_upload_link(setup):
    with TestClient(setup.app()) as client:
        assert setup.call(client, "create_upload_link", {"domain": "health"}, sub=None) == {
            "error": "insufficient_scope"}


@pytest.mark.parametrize(
    "scopes",
    [
        ["brain:training:read", "brain:training:write", "brain:health:read"],
        ["brain:health:read"],
        ["brain:training:read", "brain:health:write"],
    ],
)
def test_health_writes_need_the_health_write_and_read_scopes(setup, scopes):
    with TestClient(setup.app()) as client:
        assert setup.call(client, "create_upload_link", {"domain": "health"}, scopes) == {
            "error": "insufficient_scope"}
        link = setup.call(client, "create_upload_link", {"domain": "health"})
        setup.upload(client, link["url"])
        before = commit_count(setup.repo)
        result = setup.call(client, "attach_to_entry",
                            {"id": HEALTH_ID, "attachments": [link["upload_id"]]}, scopes)
        assert result["error"] in {"insufficient_scope", "not_found"}
    assert commit_count(setup.repo) == before


# --- download -------------------------------------------------------------------------


def test_download_link_needs_the_read_scope_and_carries_the_four_headers(setup):
    with TestClient(setup.app()) as client:
        link = setup.call(client, "create_upload_link", {"domain": "health"})
        setup.upload(client, link["url"])
        result = setup.call(client, "add_entry", {**entry(), "attachments": [link["upload_id"]]})
        args = {"id": result["id"], "name": result["attachments"][0]}
        assert setup.call(client, "create_download_link", args, ["brain:training:read"]) == {
            "error": "not_found"}
        download = setup.call(client, "create_download_link", args, ["brain:health:read"])
        assert download["url"].startswith(f"{FILES_URL}/download/")
        response = client.get(download["url"].removeprefix(FILES_URL))  # no assertion header
    assert response.status_code == 200 and response.content == PDF
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "sandbox; frame-ancestors 'none'"
    assert response.headers["x-frame-options"] == "DENY"


# --- routing --------------------------------------------------------------------------


def test_file_routes_need_no_assertion_and_mcp_still_does(setup):
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    with TestClient(setup.app()) as client:
        assert client.get("/upload/done").status_code == 200
        assert client.get("/upload/unknown-token").status_code == 410
        assert client.get("/download/unknown-token").status_code == 404
        response = client.post("/mcp", content=ping, headers=ACCEPT)
        assert (response.status_code, response.json()) == (401, {"error": "identity.missing"})
        # Paths that only look like a file route stay behind the identity check.
        for path in ("/uploadx", "/upload", "/mcp/upload/x", "/health"):
            assert client.post(path, content=ping, headers=ACCEPT).status_code == 401


@pytest.mark.parametrize("path", ["/upload/x/mcp", "/download/mcp", "/download/x/mcp"])
def test_a_file_path_never_reaches_mcp(setup, path):
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    header = assertion("ping", jti="never-used")
    with TestClient(setup.app()) as client:
        response = client.post(path, content=ping,
                               headers={**ACCEPT, "X-Gateway-Assertion": header})
    assert response.status_code in {404, 405, 410}
    assert "jsonrpc" not in response.text


def test_a_dot_segment_path_stays_in_the_files_app(setup):
    # The HTTP client would normalize "..", so the raw path goes to the ASGI app directly.
    import asyncio

    sent = []

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
        "scheme": "http", "path": "/upload/../mcp", "raw_path": b"/upload/../mcp",
        "root_path": "", "query_string": b"", "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 50000), "server": ("testserver", 80),
    }
    asyncio.run(setup.app()(scope, receive, send))
    assert sent[0]["status"] == 404


def test_the_files_app_holds_no_mcp_route(setup):
    ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    with TestClient(setup.files_app) as client:
        assert client.post("/mcp", content=ping, headers=ACCEPT).status_code == 404
        assert client.get("/health").status_code == 404


def test_the_public_files_host_reaches_files_but_not_mcp(setup):
    # BRAIN_MCP_ALLOWED_HOSTS lists only the internal host: the files host gets 421 on /mcp.
    app = setup.app(hosts=("brain-gateway:8000",))
    with TestClient(app, base_url=FILES_URL) as client:
        assert client.get("/upload/done").status_code == 200
        response = setup.rpc(client, "tools/list")
        assert response.status_code == 421


# --- CLI ------------------------------------------------------------------------------


def _env(**extra):
    env = {
        "BRAIN_GATEWAY_HMAC_KEY": gateway.b64encode(KEY),
        "BRAIN_MCP_ALLOWED_HOSTS": "brain-gateway:8000",
        "BRAIN_UPLOADS_PEPPER": "fictional-uploads-pepper-for-tests-only",
    }
    env.update(extra)
    return env


def _serve(tmp_path, root, db, *extra):
    return ["serve", "--db", str(db), "--records", str(root), "--transport", "http",
            "--gateway", "--writable", "--uploads", str(tmp_path / "staging"),
            "--public-url", FILES_URL, "--host", "0.0.0.0", *extra]


def test_cli_starts_the_gateway_with_file_routes(tmp_path):
    _writer, root, _repo, db = make_writer(tmp_path)
    with patch.dict(os.environ, _env()), patch("uvicorn.run") as run, \
            patch("personal_brain.uploads.PurgeScheduler.start") as purge:
        assert main(_serve(tmp_path, root, db)) == 0
    app = run.call_args.args[0]
    assert isinstance(app, gateway.PathDispatcher)
    assert isinstance(app.mcp_app, gateway.IdentityMiddleware)
    assert (tmp_path / "staging" / "uploads.db").is_file()
    purge.assert_called_once()
    assert "proxy_headers" not in run.call_args.kwargs


def test_cli_passes_the_proxy_options_with_file_routes(tmp_path):
    _writer, root, _repo, db = make_writer(tmp_path)
    with patch.dict(os.environ, _env(FORWARDED_ALLOW_IPS="192.0.2.0/24")), \
            patch("uvicorn.run") as run, patch("personal_brain.uploads.PurgeScheduler.start"):
        assert main(_serve(tmp_path, root, db)) == 0
    assert run.call_args.kwargs["forwarded_allow_ips"] == "192.0.2.0/24"


@pytest.mark.parametrize("value", ["", "too-short-fictional"])
def test_cli_refuses_uploads_without_a_valid_pepper(tmp_path, capsys, value):
    _writer, root, _repo, db = make_writer(tmp_path)
    with patch.dict(os.environ, _env(BRAIN_UPLOADS_PEPPER=value)), \
            patch("uvicorn.run") as run:
        assert main(_serve(tmp_path, root, db)) == 1
    err = capsys.readouterr().err
    assert "BRAIN_UPLOADS_PEPPER" in err
    if value:
        assert value not in err
    run.assert_not_called()


def test_cli_refuses_a_public_url_without_https(tmp_path, capsys):
    _writer, root, _repo, db = make_writer(tmp_path)
    argv = _serve(tmp_path, root, db)
    argv[argv.index(FILES_URL)] = "http://files.example.invalid"
    with patch.dict(os.environ, _env()), patch("uvicorn.run") as run:
        assert main(argv) == 1
    assert "https://" in capsys.readouterr().err
    run.assert_not_called()


def test_cli_still_refuses_gateway_with_auth_and_uploads(tmp_path, capsys):
    _writer, root, _repo, db = make_writer(tmp_path)
    with patch.dict(os.environ, _env()), patch("uvicorn.run") as run:
        assert main(_serve(tmp_path, root, db, "--auth")) == 1
    assert "mutually exclusive" in capsys.readouterr().err
    run.assert_not_called()
