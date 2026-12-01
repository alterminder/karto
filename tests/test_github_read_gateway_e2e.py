"""GitHub reads behind the gateway, end-to-end with the pinned agentgateway v1.7.0 binary: the proxy's
GitHub tile is credential-free, the gateway's /github-read/mcp route checks
the caller token, hides/refuses write tools via mcpAuthorization, and injects
the read-only GitHub credential from a file (backendAuth.key). The route
config is the shipped examples/github-read/config.yaml with only host, port
and token file patched to loopback fixtures. The GitHub fixture stub logs
ALL received headers: the injected read token must arrive, the caller token
must not. Skipped unless AGENTGATEWAY_BINARY points at the pinned v1.7.0
binary, like the other runtime tests.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx2
import pytest
import yaml
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from mcp.shared.exceptions import MCPError

from karto.config import ProxyRuntime, is_credential_header

from test_github_read_gateway import (
    CALLER_TOKEN, READ_TOKEN, SHA, _settings, fixture_github_server,
)
from test_serve_http import _wait_for_port, asyncio_run

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = ROOT / "examples" / "github-read" / "config.yaml"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _route_config(work: Path, stub_port: int, gateway_port: int) -> dict:
    """The shipped example route, patched only where a local run must differ:
    listener port, upstream host, the credential file, and the two env
    templates (resolved here instead of by the deployment's secret sync)."""
    config = yaml.safe_load(EXAMPLE_CONFIG.read_text())
    config["gateways"]["karto"]["port"] = gateway_port
    config["config"]["session"]["key"] = "c" * 64
    route = config["routes"][0]
    assert route["matches"] == [{"path": {"pathPrefix": "/github-read/mcp"}}]
    route["policies"]["apiKey"]["keys"] = [{"key": CALLER_TOKEN}]
    token_file = work / "github-read-token"
    token_file.write_text(READ_TOKEN)
    token_file.chmod(0o600)
    route["policies"]["backendAuth"]["key"]["value"]["file"] = str(token_file)
    route["backends"][0]["mcp"]["targets"][0]["mcp"]["host"] = f"http://127.0.0.1:{stub_port}/mcp"
    return config


def test_github_read_route_end_to_end(tmp_path, monkeypatch):
    binary = os.environ.get("AGENTGATEWAY_BINARY")
    if not binary:
        pytest.skip("agentgateway v1.7.0 unavailable; set AGENTGATEWAY_BINARY to the official binary")
    monkeypatch.setenv("KARTO_TEST_GATEWAY_TOKEN", CALLER_TOKEN)
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)

    stub_port, gateway_port = _free_port(), _free_port()
    work = Path(tempfile.mkdtemp(prefix="karto-cb13-e2e-"))
    header_log = work / "upstream-headers.jsonl"
    write_log = work / "writes.log"
    monkeypatch.setenv("KARTO_STUB_WRITE_LOG", str(write_log))
    config = _route_config(work, stub_port, gateway_port)
    (work / "config.yaml").write_text(json.dumps(config))
    stub = fixture_github_server(stub_port, header_log)
    agw_log = (work / "agw.log").open("w")
    gateway = subprocess.Popen([binary, "-f", str(work / "config.yaml")],
                               stdout=agw_log, stderr=subprocess.STDOUT)
    runtime = None
    try:
        _wait_for_port(gateway_port)
        url = f"http://127.0.0.1:{gateway_port}/github-read/mcp"

        async def direct():
            # Write tool: registered upstream, refused by mcpAuthorization
            # with the specific HTTP 400 "unknown resource" error.
            async with Client(StreamableHttpTransport(
                    url, headers={"Authorization": f"Bearer {CALLER_TOKEN}"})) as client:
                tools = {t.name for t in await client.list_tools()}
                assert "get_commit" in tools
                assert not tools & {"create_branch", "push_files", "create_pull_request"}
                with pytest.raises(MCPError) as refusal:
                    await client.call_tool("create_branch", {
                        "owner": "demo", "repo": "shop", "branch": "x"})
                assert refusal.value.code == -32602
                assert refusal.value.message == "unknown resource"
            # No caller token: the apiKey policy refuses the request with 401.
            async with httpx2.AsyncClient() as http:
                response = await http.post(url, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                assert response.status_code == 401, response.text

        asyncio.run(direct())
        assert not write_log.exists(), "a write reached the GitHub stub"

        # The proxy: GitHub as a plain credential-free URL upstream.
        runtime = ProxyRuntime(_settings(tmp_path, url))

        async def through_proxy():
            async with Client(runtime.proxy) as client:
                commit = await client.call_tool(
                    "github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA})
                # The write tool is hidden by mcpAuthorization, so the proxy's
                # guard refuses the now-unknown name before any upstream call.
                write = await client.call_tool("github_create_branch", {
                    "owner": "demo", "repo": "shop", "branch": "x"},
                    raise_on_error=False)
                return commit, write

        commit, write = asyncio_run(through_proxy())
        assert commit.content[0].text
        assert "demo/shop@" + SHA in runtime.graph.node_keys("Commit")
        assert write.is_error
        assert "this call could not be checked, so it was not sent upstream" in write.content[0].text
        assert not write_log.exists(), "a write reached the GitHub stub"

        text = header_log.read_text()
        seen = [json.loads(line) for line in text.splitlines()]
        assert seen, "no upstream request reached the GitHub stub"
        # Every upstream HTTP request carries only the injected read token
        # in Authorization, and NO other credential header at all: a token
        # injected in X-GitHub-Token/X-Api-Key/... would pass through
        # agentgateway to the fixture, so its mere presence is a leak.
        for headers in seen:
            assert headers.get("authorization") == f"Bearer {READ_TOKEN}", headers
            for name in headers:
                if name != "authorization":
                    assert not is_credential_header(name), (name, headers[name])
        assert CALLER_TOKEN not in text
    finally:
        if runtime is not None:
            runtime.close()
        for proc in (gateway, stub):
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)
        agw_log.close()