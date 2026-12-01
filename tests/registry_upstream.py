"""A replay stub for the OCI registry sample (mapping-declared node types).

A stdio MCP server replaying canned tag and digest lists under the registry's
reviewed read tool names, in the shape the registry returns them: a bare JSON
array as text (like github-mcp-server's list tools). Run as
``python tests/registry_upstream.py``.
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("FASTMCP_SHOW_SERVER_BANNER", "false")
os.environ.setdefault("FASTMCP_ENABLE_RICH_LOGGING", "false")
os.environ.setdefault("FASTMCP_LOG_LEVEL", "CRITICAL")

from fastmcp import FastMCP  # noqa: E402
from mcp.types import CallToolResult, TextContent  # noqa: E402

DIGEST1 = "sha256:" + "1" * 64
DIGEST2 = "sha256:" + "2" * 64

TAGS = [
    {"repository": "demo/shop", "tag": "v1.2.0", "digest": DIGEST1,
     "pushed_at": "2026-11-15T10:20:00Z"},
    {"repository": "demo/shop", "tag": "v1.3.0", "digest": DIGEST2,
     "pushed_at": "2026-11-15T10:30:00Z"},
    {"repository": "demo/shop", "tag": "latest", "digest": DIGEST2,
     "pushed_at": "2026-11-15T10:31:00Z"},
]
DIGESTS = [
    {"repository": "demo/shop", "digest": DIGEST1,
     "pushed_at": "2026-11-15T10:21:00Z"},
    {"repository": "demo/shop", "digest": DIGEST2,
     "pushed_at": "2026-11-15T10:22:00Z"},
]

mcp = FastMCP("registry")


def _rows(payload: list[dict]) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload))]
    )


@mcp.tool(annotations={"readOnlyHint": True})
def list_tags(repository: str = "") -> CallToolResult:
    return _rows(TAGS)


@mcp.tool(annotations={"readOnlyHint": True})
def list_digests(repository: str = "") -> CallToolResult:
    return _rows(DIGESTS)


if __name__ == "__main__":
    mcp.run()
