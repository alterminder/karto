"""Section 5: ``karto serve`` with a real streamable-HTTP upstream.

A FastMCP streamable-http stub runs as a subprocess; the proxy connects by URL
with an auth header. The test proves the header arrives at the upstream, that
mapping works over HTTP, that a missing header variable is a clear startup
error, and that the homelab example and serve help are wired up.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from fastmcp import Client

from karto import cli
from karto.config import build_runtime, load_settings, mcp_config

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-secret-token"
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_port(port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"HTTP upstream on port {port} never became ready")


def _write_config(tmp_path: Path, port: int, variable: str = "KARTO_TEST_TOKEN") -> Path:
    config = tmp_path / "proxy.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "mappings": str(ROOT / "mappings"),
                "node_cap": 500,
                "evidence_root": str(tmp_path / "evidence"),
                "upstreams": {
                    "github": {
                        "prefix": "github",
                        "url": f"http://127.0.0.1:{port}/mcp",
                        "headers": {"Authorization": f"Bearer ${{{variable}}}"},
                    },
                    # A second upstream so FastMCP exposes the server prefix
                    # (it only prefixes with two or more upstreams); the demo
                    # and homelab configs likewise run several upstreams.
                    "kubernetes": {
                        "prefix": "kubernetes",
                        "command": [
                            sys.executable,
                            "-m",
                            "karto.stubs.fixtures",
                            "kubernetes",
                        ],
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return config


@pytest.fixture()
def http_upstream():
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "tests" / "http_upstream.py"), str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_port(port)
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_url_upstream_forwards_header_and_maps_over_http(
    http_upstream, tmp_path, monkeypatch
):
    monkeypatch.setenv("KARTO_TEST_TOKEN", TOKEN)
    config = _write_config(tmp_path, http_upstream)
    runtime = build_runtime(config, evidence_root=tmp_path / "evidence")

    async def scenario():
        async with Client(runtime.proxy) as client:
            echo = await client.call_tool("github_echo_header", {})
            commit = await client.call_tool(
                "github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA}
            )
            return echo, commit

    try:
        echo, commit = asyncio_run(scenario())
        # The configured header reached the upstream verbatim.
        assert echo.content[0].text == f"Bearer {TOKEN}"
        # Mapping works over HTTP: the commit fixture became a Commit node.
        assert "demo/shop@" + SHA in runtime.graph.node_keys("Commit")
        assert commit.content[0].text
    finally:
        runtime.close()


def test_modern_front_client_reaches_handshake_only_http_upstream(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("KARTO_TEST_TOKEN", TOKEN)
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "tests" / "http_upstream.py"),
            str(port),
            "--handshake-only",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    runtime = None
    try:
        _wait_for_port(port)
        config = _write_config(tmp_path, port)
        runtime = build_runtime(config, evidence_root=tmp_path / "evidence")

        async def scenario():
            async with Client(runtime.proxy) as client:
                return await client.call_tool(
                    "github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA}
                )

        commit = asyncio_run(scenario())
        assert "demo/shop@" + SHA in runtime.graph.node_keys("Commit")
        assert commit.content[0].text
    finally:
        if runtime is not None:
            runtime.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_missing_header_variable_is_a_clear_startup_error(tmp_path, monkeypatch):
    monkeypatch.delenv("KARTO_MISSING_VAR", raising=False)
    config = _write_config(tmp_path, 9, variable="KARTO_MISSING_VAR")
    settings = load_settings(config)
    with pytest.raises(ValueError, match="KARTO_MISSING_VAR"):
        mcp_config(settings)


def test_header_templates_are_kept_but_values_are_not_stored(tmp_path, monkeypatch):
    monkeypatch.setenv("KARTO_TEST_TOKEN", TOKEN)
    config = _write_config(tmp_path, 9)
    settings = load_settings(config)
    upstream = settings.upstreams[0]
    # Only the template lives in the settings, never the resolved value.
    assert upstream.headers == (("Authorization", "Bearer ${KARTO_TEST_TOKEN}"),)
    resolved = mcp_config(settings)["mcpServers"]["github"]["headers"]
    assert resolved == {"Authorization": f"Bearer {TOKEN}"}
    assert TOKEN not in yaml.safe_dump(
        {"upstreams": {"github": {"headers": dict(upstream.headers)}}}
    )


def test_homelab_example_loads_with_url_upstreams():
    settings = load_settings(ROOT / "proxy.live.example.yaml")
    assert all(upstream.url for upstream in settings.upstreams)
    assert all(upstream.command is None for upstream in settings.upstreams)
    by_name = {upstream.name: upstream for upstream in settings.upstreams}
    # The GitHub tile is credential-free of GitHub — it carries only
    # the gateway route's caller token; the gateway injects the read token.
    assert by_name["github"].url == "https://gateway.example.com/github-read/mcp"
    assert by_name["github"].headers == (
        ("Authorization", "Bearer ${MCP_GITHUB_READ_GATEWAY_TOKEN}"),
    )
    assert settings.repo_roles() == {
        "owner/app-repo": "app", "owner/gitops-config": "config",
    }


def test_serve_help_states_one_session(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["serve", "--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "One proxy process serves one agent session." in out
    assert "--stdio" in out and "--http" in out


def test_serve_stdio_exposes_graph_path_and_prefixed_upstreams():
    import json
    import os

    env = {
        **os.environ,
        "FASTMCP_LOG_LEVEL": "CRITICAL",
        "FASTMCP_SHOW_SERVER_BANNER": "false",
        "FASTMCP_ENABLE_RICH_LOGGING": "false",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "karto.cli",
            "serve",
            "--config",
            str(ROOT / "proxy.yaml"),
            "--stdio",
            # Never the default 8765: a user's own demo may hold it.
            "--viewer-port",
            str(_free_port()),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        text=True,
        bufsize=1,
    )

    def send(obj):
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def read():
        line = proc.stdout.readline()
        return json.loads(line) if line.strip() else None

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1"},
                },
            }
        )
        assert read() is not None
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        response = read()
        tools = {tool["name"] for tool in response["result"]["tools"]}
        assert "graph_path" in tools
        assert "github_get_commit" in tools
        assert "kubernetes_pods_list" in tools
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)

def test_agent_headers_never_reach_the_upstream(http_upstream, tmp_path):
    """The agent's own Authorization header stops at Karto (README: the agent
    never holds, and so never supplies, upstream credentials)."""
    config = tmp_path / "proxy.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "mappings": str(ROOT / "mappings"),
                "evidence_root": str(tmp_path / "evidence"),
                "upstreams": {
                    "github": {
                        "prefix": "github",
                        "url": f"http://127.0.0.1:{http_upstream}/mcp",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    runtime = build_runtime(config, evidence_root=tmp_path / "evidence")
    port = _free_port()

    async def scenario():
        import asyncio

        from fastmcp.client.transports import StreamableHttpTransport

        server = asyncio.create_task(
            runtime.proxy.run_async(
                transport="streamable-http",
                host="127.0.0.1",
                port=port,
                show_banner=False,
            )
        )
        try:
            await asyncio.to_thread(_wait_for_port, port)
            transport = StreamableHttpTransport(
                f"http://127.0.0.1:{port}/mcp",
                headers={"Authorization": "Bearer agent-chosen-token"},
            )
            async with Client(transport) as client:
                return await client.call_tool("echo_header", {})
        finally:
            server.cancel()

    try:
        echo = asyncio_run(scenario())
        assert echo.content[0].text == ""
    finally:
        runtime.close()
