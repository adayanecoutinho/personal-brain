"""serverInfo carries the package version, in both protocol eras."""

from __future__ import annotations

from importlib.metadata import version

import anyio
import httpx2
import pytest

from personal_brain import __version__
from personal_brain.server import create_server

STAMP = "io.modelcontextprotocol/serverInfo"


def test_the_package_version_has_one_value():
    assert __version__ == version("personal-brain")


@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_server_info_version_is_not_empty(db, mode):
    """Legacy: initialize's serverInfo. Auto: server/discover, then the 2026-07-28 _meta stamp.

    `mode="2026-07-28"` skips server/discover, so the client reads no stamp: auto is the
    path that negotiates the modern era and still reads the server's identity.
    """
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
                    tools = await client.list_tools()
                    return client.protocol_version, client.server_info, tools.meta

    negotiated, info, meta = anyio.run(run)
    assert (negotiated == "2026-07-28") == (mode == "auto")
    assert info is not None
    assert (info.name, info.version) == ("personal-brain", __version__)
    assert info.version
    if mode == "auto":  # every 2026-07-28 result carries the stamp, tools/list included
        assert (meta or {})[STAMP] == {"name": "personal-brain", "version": __version__}
