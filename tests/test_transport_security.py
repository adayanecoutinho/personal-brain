"""Host and Origin checks in the plain HTTP and public modes (MCP 2026-07-28 hardening, step 2).

Hosts and origins are fictional (`.example.invalid`). The public-mode HTTP tests, which need an
OAuth token, are in test_oauth.py.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest
from mcp.server.mcpserver import MCPServer
from starlette.testclient import TestClient

from personal_brain.cli import local_transport_security, main, public_transport_security
from personal_brain.server import create_server

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "fictional-client", "version": "0"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
EVIL_ORIGIN = "https://rebinding.example.invalid"


def _statuses(app, requests):
    """Status of each (host, origin) POST of initialize, through one running app."""
    statuses = []
    with TestClient(app) as client:
        for host, origin in requests:
            headers = {**ACCEPT, "Host": host}
            if origin is not None:
                headers["Origin"] = origin
            response = client.post("/mcp", content=json.dumps(INITIALIZE), headers=headers)
            statuses.append(response.status_code)
    return statuses


def test_local_defaults_to_loopback_on_any_port():
    security = local_transport_security({})
    assert security.enable_dns_rebinding_protection
    assert security.allowed_hosts == ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    assert security.allowed_origins == ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]


def test_local_hosts_come_from_the_environment_when_set():
    security = local_transport_security({"BRAIN_MCP_ALLOWED_HOSTS": " brain-a:8000 , brain-b:8000 "})
    assert security.allowed_hosts == ["brain-a:8000", "brain-b:8000"]


def test_local_refuses_an_empty_host_list():
    with pytest.raises(ValueError, match="BRAIN_MCP_ALLOWED_HOSTS"):
        local_transport_security({"BRAIN_MCP_ALLOWED_HOSTS": " , "})


@pytest.mark.parametrize(
    ("url", "hosts", "origin"),
    [
        ("https://brain.example.invalid", ["brain.example.invalid", "brain.example.invalid:*"],
         "https://brain.example.invalid"),
        ("https://Brain.Example.Invalid:8443/", ["brain.example.invalid:8443"],
         "https://brain.example.invalid:8443"),
    ],
)
def test_public_allows_only_the_public_url(url, hosts, origin):
    security = public_transport_security(url)
    assert security.enable_dns_rebinding_protection
    assert security.allowed_hosts == hosts
    assert security.allowed_origins == [origin]


def test_public_refuses_a_url_without_host():
    with pytest.raises(ValueError, match="no host"):
        public_transport_security("https://")


@pytest.mark.parametrize("bind", ["0.0.0.0", "127.0.0.1"])
def test_plain_http_checks_host_and_origin_on_any_bind_address(db, bind):
    app = create_server(db).streamable_http_app(
        host=bind, transport_security=local_transport_security({})
    )
    assert _statuses(app, [
        ("localhost:18000", None),  # an SSH tunnel on another local port
        ("127.0.0.1:8000", "http://localhost:18000"),
        ("localhost:8000", EVIL_ORIGIN),
        ("localhost:8000", "null"),
        ("rebinding.example.invalid:8000", None),
    ]) == [200, 200, 403, 403, 421]


def test_without_explicit_settings_the_sdk_skips_the_checks_off_loopback(db):
    """Why the setting is explicit: on 0.0.0.0 the SDK alone validates neither header."""
    app = create_server(db).streamable_http_app(host="0.0.0.0")
    assert _statuses(app, [("rebinding.example.invalid:8000", EVIL_ORIGIN)]) == [200]


def test_serve_passes_the_settings_in_plain_http_mode(db):
    with patch.dict(os.environ, {}, clear=False), patch.object(MCPServer, "run") as run:
        os.environ.pop("BRAIN_MCP_ALLOWED_HOSTS", None)
        code = main(["serve", "--db", str(db), "--transport", "http", "--host", "0.0.0.0"])
    assert code == 0
    security = run.call_args.kwargs["transport_security"]
    assert security.enable_dns_rebinding_protection
    assert security.allowed_hosts == ["127.0.0.1:*", "localhost:*", "[::1]:*"]


def test_serve_refuses_an_empty_host_list_in_plain_http_mode(db, capsys):
    with patch.dict(os.environ, {"BRAIN_MCP_ALLOWED_HOSTS": ","}), patch.object(MCPServer, "run") as run:
        code = main(["serve", "--db", str(db), "--transport", "http"])
    assert code == 1 and "BRAIN_MCP_ALLOWED_HOSTS" in capsys.readouterr().err
    run.assert_not_called()


def test_stdio_takes_no_settings(db):
    with patch.dict(os.environ, {"BRAIN_MCP_ALLOWED_HOSTS": ","}), patch.object(MCPServer, "run") as run:
        assert main(["serve", "--db", str(db)]) == 0
    assert run.call_args.kwargs == {}


def test_serve_passes_the_settings_in_public_mode(db, tmp_path):
    env = {
        "GITHUB_CLIENT_ID": "ov_example_client_id",
        "GITHUB_CLIENT_SECRET": "example-github-secret",
        "ALLOWED_GITHUB_USER_ID": "10000001",
        "TOKEN_PEPPER": "test-pepper-value-not-used-in-production-xx",
    }
    seen = {}
    original = MCPServer.streamable_http_app

    def spy(self, **kwargs):
        seen.update(kwargs)
        return original(self, **kwargs)

    with patch.dict(os.environ, env), patch.object(MCPServer, "streamable_http_app", spy), \
            patch("uvicorn.run") as run:
        code = main([
            "serve", "--db", str(db), "--transport", "http", "--host", "0.0.0.0", "--auth",
            "--auth-db", str(tmp_path / "auth.db"), "--public-url", "https://brain.example.invalid",
        ])
    assert code == 0 and run.called
    security = seen["transport_security"]
    assert security.allowed_hosts == ["brain.example.invalid", "brain.example.invalid:*"]
    assert security.allowed_origins == ["https://brain.example.invalid"]
