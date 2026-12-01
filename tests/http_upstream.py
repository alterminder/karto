"""A real streamable-HTTP upstream used by the serve tests.

It exposes a mappable ``get_commit`` (returns the GitHub fixture) and an
unmapped ``echo_header`` that reports the Authorization header the proxy
forwarded, so a test can prove the header arrived and that mapping works over
HTTP. Run as: ``python tests/http_upstream.py <port> [token]``; with a token,
any request without ``Authorization: Bearer <token>`` gets 401.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("FASTMCP_SHOW_SERVER_BANNER", "false")
os.environ.setdefault("FASTMCP_ENABLE_RICH_LOGGING", "false")
os.environ.setdefault("FASTMCP_LOG_LEVEL", "CRITICAL")

from fastmcp import FastMCP  # noqa: E402
from fastmcp.server.dependencies import get_http_headers  # noqa: E402
from mcp.types import CallToolResult, TextContent  # noqa: E402

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"

mcp = FastMCP("http-upstream")


@mcp.tool(annotations={"readOnlyHint": True})
def get_commit(
    owner: str, repo: str, sha: str, detail: str = "stats"
) -> CallToolResult:
    if not owner or not repo or not sha:
        raise ValueError("owner, repo and sha are required")
    envelope = json.loads(
        (FIXTURES / "github" / "get_commit.json").read_text(encoding="utf-8")
    )
    content = [
        TextContent(type="text", text=block["text"])
        for block in envelope["content"]
        if block.get("type") == "text"
    ]
    structured = envelope.get("structuredContent")
    if structured is not None:
        return CallToolResult(content=content, structuredContent=structured)
    return CallToolResult(content=content)


@mcp.tool(annotations={"readOnlyHint": True})
def echo_header() -> CallToolResult:
    headers = get_http_headers(include={"authorization"})
    auth = headers.get("authorization", "")
    return CallToolResult(content=[TextContent(type="text", text=auth)])


if __name__ == "__main__":
    port = int(sys.argv[1])
    mode = sys.argv[2] if len(sys.argv) >= 3 else None
    if mode == "--review-tools":
        @mcp.tool(annotations={"readOnlyHint": False})
        def inspect_status() -> str:
            return "status observed"

        @mcp.tool()
        def unknown_tool() -> str:
            return "unreviewed"

        mode = None
    if mode is None:
        mcp.run(
            transport="streamable-http",
            host="127.0.0.1",
            port=port,
            show_banner=False,
        )
    elif mode == "--handshake-only":
        import uvicorn

        app = mcp.http_app()
        unsupported = (
            b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,'
            b'"message":"protocol version \\"2026-07-28\\" is not supported by this server"}}'
        )

        async def handshake_only(scope, receive, send):
            if scope["type"] == "http" and dict(scope["headers"]).get(
                b"mcp-protocol-version"
            ) == b"2026-07-28":
                await send(
                    {
                        "type": "http.response.start",
                        "status": 400,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(unsupported)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": unsupported})
                return
            await app(scope, receive, send)

        uvicorn.run(
            handshake_only,
            host="127.0.0.1",
            port=port,
            log_level="critical",
            lifespan="on",
        )
    else:
        import uvicorn

        app = mcp.http_app()
        expected = f"Bearer {mode}".encode()

        async def guarded(scope, receive, send):
            if scope["type"] == "http" and dict(scope["headers"]).get(
                b"authorization"
            ) != expected:
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-length", b"0")]})
                await send({"type": "http.response.body", "body": b""})
                return
            await app(scope, receive, send)

        uvicorn.run(guarded, host="127.0.0.1", port=port, log_level="critical",
                    lifespan="on")