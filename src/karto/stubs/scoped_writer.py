"""Loopback-only stub Kubernetes writer MCP server (no cluster is touched).

Shared by ``karto demo --fixer`` and ``tests/test_scoped_gateway_e2e.py`` so both
exercise the exact same stub tools behind agentgateway + ``karto scope-check``.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

os.environ.setdefault("FASTMCP_LOG_LEVEL", "CRITICAL")
os.environ.setdefault("FASTMCP_SHOW_SERVER_BANNER", "false")
os.environ.setdefault("FASTMCP_ENABLE_RICH_LOGGING", "false")

from fastmcp import FastMCP  # noqa: E402
from fastmcp.server.dependencies import get_http_headers  # noqa: E402

STUB_NOTE = "stub writer — no cluster is touched"


def build_stub_server(
    *,
    write_log: Path | None = None,
    header_log: Path | None = None,
    restart_log: Path | None = None,
) -> FastMCP:
    mcp = FastMCP("stub-k8s")

    def _record_mode_header() -> None:
        if header_log is None:
            return
        headers = {k.lower(): v for k, v in get_http_headers(include_all=True).items()}
        if "x-scope-check-mode" in headers:
            with header_log.open("a", encoding="utf-8") as handle:
                handle.write(headers["x-scope-check-mode"] + "\n")

    @mcp.tool
    def pods_get(namespace: str, name: str) -> dict[str, Any]:
        _record_mode_header()
        return {
            "kind": "Pod",
            "metadata": {"namespace": namespace, "name": name},
            "stub": True,
            "note": STUB_NOTE,
        }

    @mcp.tool
    def resources_get(
        apiVersion: str, kind: str, namespace: str, name: str
    ) -> dict[str, Any]:
        _record_mode_header()
        return {
            "kind": kind,
            "apiVersion": apiVersion,
            "metadata": {"namespace": namespace, "name": name},
            "stub": True,
            "note": STUB_NOTE,
        }

    @mcp.tool
    def events_list(namespace: str) -> dict[str, Any]:
        _record_mode_header()
        return {
            "kind": "EventList",
            "namespace": namespace,
            "items": [],
            "stub": True,
            "note": STUB_NOTE,
        }

    @mcp.tool
    def pods_delete(namespace: str, name: str) -> dict[str, Any]:
        _record_mode_header()
        if write_log is not None:
            with write_log.open("a", encoding="utf-8") as handle:
                handle.write(f"{namespace}/{name}\n")
        if restart_log is not None:
            entry = {
                "namespace": namespace,
                "name": name,
                "deleted_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "mode": "pass",
            }
            with restart_log.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return {
            "kind": "Pod",
            "metadata": {"namespace": namespace, "name": name},
            "deleted": True,
            "stub": True,
            "note": STUB_NOTE,
        }

    return mcp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Loopback-only stub Kubernetes writer MCP server (no cluster is touched)."
    )
    parser.add_argument("--port", type=int, required=True, help="loopback bind port")
    parser.add_argument("--write-log", type=Path, default=None, help="optional path to append deleted pods")
    parser.add_argument("--header-log", type=Path, default=None, help="optional path to log leaked mode headers")
    parser.add_argument("--restart-log", type=Path, default=None, help="optional JSONL path recording stub restarts for post-action health checks")
    args = parser.parse_args(argv)
    mcp = build_stub_server(write_log=args.write_log, header_log=args.header_log, restart_log=args.restart_log)
    mcp.run(transport="http", host="127.0.0.1", port=args.port, show_banner=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
