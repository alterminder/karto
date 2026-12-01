"""GitHub reads behind the gateway: the proxy's GitHub upstream needs no GitHub credential.

A stub gateway stands in for agentgateway's /github-read/mcp route: it
records every incoming header (so a leaked credential in ANY header is
caught), checks the caller token when the route is strict, injects the
read-only GitHub credential itself, and forwards to the real GitHub fixture
stub over HTTP. The proxy is configured with the gateway URL only — no
GitHub token in the YAML, the Connections store, or the environment — and
the fixture proves the injected credential (not the caller token) arrived
upstream. calls.jsonl assertions cover both credential fingerprint cases: the
strict route fingerprints the gateway CALLER token (a caller credential,
never a GitHub credential); a route without a caller token records 'none'.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml
from fastmcp import Client

from karto.config import ProxyRuntime, is_credential_header, load_settings
from karto.connections import LiveSession
from karto.store import credential_fingerprint_key, open_store

from test_serve_http import _free_port, _wait_for_port, asyncio_run

ROOT = Path(__file__).resolve().parents[1]
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
CALLER_TOKEN = "gateway-caller-token-cb13"
READ_TOKEN = "github-read-token-injected-by-gateway"
OLD_PAT = "ghp_old_personal_access_token"


def fixture_github_server(port: int, log: Path) -> subprocess.Popen:
    """The real GitHub fixture stub over streamable HTTP; ALL received
    headers are logged, so a token leaked in any header (not only
    Authorization) is caught at the upstream boundary."""
    code = (
        "import json, sys\n"
        "from fastmcp import FastMCP\n"
        "from fastmcp.server.dependencies import get_http_headers\n"
        "from fastmcp.server.middleware import Middleware\n"
        "from karto.stubs.fixtures import register_github, register_github_writes\n"
        "class Log(Middleware):\n"
        "    async def on_message(self, context, call_next):\n"
        "        headers = get_http_headers(include_all=True)\n"
        f"        open({str(log)!r}, 'a').write(json.dumps(headers) + '\\n')\n"
        "        return await call_next(context)\n"
        "mcp = FastMCP('fixture-github')\n"
        "register_github(mcp)\n"
        "register_github_writes(mcp)\n"
        "mcp.add_middleware(Log())\n"
        f"mcp.run(transport='streamable-http', host='127.0.0.1', port={port}, show_banner=False)\n"
    )
    env = {
        **os.environ,
        "FASTMCP_SHOW_SERVER_BANNER": "false",
        "FASTMCP_ENABLE_RICH_LOGGING": "false",
        "FASTMCP_LOG_LEVEL": "CRITICAL",
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, env=env,
    )
    _wait_for_port(port)
    return proc


@contextlib.contextmanager
def stub_gateway(*, require_caller_token: bool = True):
    """The /github-read/mcp stand-in. Records every incoming header at the
    gateway boundary (gateway_log), checks the caller token when strict,
    then the read credential replaces Authorization on every forwarded
    request. Yields (url, upstream_log, gateway_log)."""
    stub_port, gateway_port = _free_port(), _free_port()
    work = Path(tempfile.mkdtemp(prefix="karto-cb13-"))
    log = work / "upstream-headers.jsonl"
    gateway_log = work / "gateway-headers.jsonl"

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def proxy(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            with gateway_log.open("a") as handle:
                handle.write(json.dumps({k.lower(): v for k, v in self.headers.items()}) + "\n")
            if require_caller_token and self.headers.get("Authorization") != f"Bearer {CALLER_TOKEN}":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            # The route serves MCP at its own path; the upstream serves /mcp.
            path = "/mcp" if self.path.startswith("/github-read/mcp") else self.path
            conn = http.client.HTTPConnection("127.0.0.1", stub_port, timeout=60)
            try:
                headers = {
                    k: v for k, v in self.headers.items()
                    if k.lower() not in ("host", "connection", "content-length",
                                         "transfer-encoding", "authorization")
                }
                headers["Authorization"] = f"Bearer {READ_TOKEN}"
                conn.request(self.command, path, body=body, headers=headers)
                resp = conn.getresponse()
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    if k.lower() not in ("content-length", "transfer-encoding", "connection"):
                        self.send_header(k, v)
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    self.wfile.write(line)
                    self.wfile.flush()
            except OSError:
                pass  # the client hung up (e.g. closed its SSE stream)
            finally:
                conn.close()

        do_POST = do_GET = do_DELETE = proxy

    server = ThreadingHTTPServer(("127.0.0.1", gateway_port), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc = fixture_github_server(stub_port, log)
    try:
        yield f"http://127.0.0.1:{gateway_port}/github-read/mcp", log, gateway_log
    finally:
        server.shutdown()
        server.server_close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _settings(tmp_path, url, *, github_headers=True):
    """GitHub as a plain URL upstream pointed at the gateway route; no GitHub
    credential anywhere. A second upstream keeps FastMCP's github_ prefix."""
    github = {"prefix": "github", "url": url}
    if github_headers:
        github["headers"] = {"Authorization": "Bearer ${KARTO_TEST_GATEWAY_TOKEN}"}
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump({
        "mappings": str(ROOT / "mappings"),
        "evidence_root": str(tmp_path / "evidence"),
        "repositories": [
            {"name": "demo/shop", "role": "app"},
            {"name": "alterminder/homelab", "role": "config"},
        ],
        "upstreams": {
            "github": github,
            "kubernetes": {
                "prefix": "kubernetes",
                "command": [sys.executable, "-m",
                            "karto.stubs.fixtures", "kubernetes"],
            },
        },
    }))
    return load_settings(path)


def _github_receipts(evidence_root: Path) -> list[dict]:
    records = []
    for path in sorted(evidence_root.glob("*/calls.jsonl")):
        for line in path.read_text().splitlines():
            record = json.loads(line)
            if record.get("server") == "github" and not record.get("refused"):
                records.append(record)
    return records


def _expected_fingerprint(data_dir: Path, secret: str) -> str:
    key = credential_fingerprint_key(data_dir)
    return hmac.new(key, secret.encode("utf-8"), hashlib.sha256).hexdigest()[:12]


def _assert_only_read_token_upstream(log: Path, gateway_log: Path, *, caller: bool):
    """Containment at BOTH boundaries: the fixture saw only the injected read
    token in any header; the gateway saw only the caller token (strict) or no
    credential header at all (auth_type none) — never READ_TOKEN or OLD_PAT."""
    text = log.read_text()
    seen = [json.loads(line) for line in text.splitlines()]
    assert seen, "no upstream request reached the fixture"
    for headers in seen:
        assert headers.get("authorization") == f"Bearer {READ_TOKEN}", headers
        for name, value in headers.items():
            if name != "authorization":
                # No other credential header may reach the fixture at all:
                # the gateway forwards it, so its presence is a leak even
                # when the value is not one of the known tokens.
                assert not is_credential_header(name), (name, value)
                assert READ_TOKEN not in value and CALLER_TOKEN not in value and OLD_PAT not in value, (name, value)
    assert CALLER_TOKEN not in text and OLD_PAT not in text
    gate = [json.loads(line) for line in gateway_log.read_text().splitlines()]
    assert gate, "no request reached the stub gateway"
    for headers in gate:
        assert READ_TOKEN not in json.dumps(headers) and OLD_PAT not in json.dumps(headers)
        for name in headers:
            if name != "authorization":
                assert not is_credential_header(name), (name, headers[name])
        if caller:
            assert headers.get("authorization") == f"Bearer {CALLER_TOKEN}", headers
        else:
            assert "authorization" not in headers, headers
            assert not any(CALLER_TOKEN in value for value in headers.values()), headers


def test_credential_free_github_upstream_gets_the_injected_read_token(tmp_path, monkeypatch):
    monkeypatch.setenv("KARTO_TEST_GATEWAY_TOKEN", CALLER_TOKEN)
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    with stub_gateway() as (url, log, gateway_log):
        runtime = ProxyRuntime(_settings(tmp_path, url), data_dir=tmp_path / "data")

        async def scenario():
            async with Client(runtime.proxy) as client:
                commit = await client.call_tool(
                    "github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA})
                pr = await client.call_tool("github_pull_request_read", {
                    "method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42})
                # The repository pin refuses a foreign repository before any
                # upstream call (the allowlist half of the /github-read/mcp route).
                foreign = await client.call_tool(
                    "github_get_commit",
                    {"owner": "someone", "repo": "else", "sha": SHA},
                    raise_on_error=False)
                return commit, pr, foreign

        try:
            commit, pr, foreign = asyncio_run(scenario())
            assert commit.content[0].text
            assert pr.structured_content["number"] == 42
            assert "demo/shop@" + SHA in runtime.graph.node_keys("Commit")
            assert foreign.is_error
            assert "not for the configured repository" in foreign.content[0].text
            assert "alterminder/homelab, demo/shop" in foreign.content[0].text
            # The settings never held a GitHub credential: only the caller
            # token template, resolved from the environment at connect time.
            assert all(u.secret_headers == () for u in runtime.settings.upstreams)
        finally:
            runtime.close()
        _assert_only_read_token_upstream(log, gateway_log, caller=True)
        # On the strict route the receipt fingerprints the gateway
        # CALLER token (a caller credential), never a GitHub credential.
        receipts = _github_receipts(tmp_path / "evidence")
        assert receipts, "no GitHub call receipt recorded"
        expected = _expected_fingerprint(tmp_path / "data", CALLER_TOKEN)
        for record in receipts:
            assert record["credentials"] == [{"kind": "bearer", "fingerprint": expected}], record
        assert expected != _expected_fingerprint(tmp_path / "data", READ_TOKEN)
        assert expected != _expected_fingerprint(tmp_path / "data", OLD_PAT)


def test_connections_github_tile_without_a_token_reaches_the_gateway(tmp_path, monkeypatch):
    """The Connections-page path: a tile that once held a PAT moves to the
    credential-free gateway URL, Remove token clears the stored secret, and
    reads work with auth_type none (the route needs no caller token here).
    The stub gateway records what the proxy sent: no credential header may
    arrive at all, and calls.jsonl records fingerprint 'none'."""
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    with stub_gateway(require_caller_token=False) as (url, log, gateway_log):
        settings = replace(_settings(tmp_path, url, github_headers=False), upstreams=())
        store = open_store(tmp_path / "data")
        live = None
        try:
            store.seed(settings.upstreams)
            store.save("github", {
                "enabled": True, "url": "http://127.0.0.1:9/mcp",
                "auth_type": "bearer", "token": OLD_PAT,
            }, known=True)
            # Move to the gateway route and remove the GitHub credential.
            store.save("github", {"url": url, "auth_type": "none", "remove_token": True}, known=True)
            store.save("kubernetes", {
                "enabled": True, "url": "http://127.0.0.1:9/mcp",
            }, known=True)
            row = store.row("github")
            assert row["secret"] is None and row["auth_type"] == "none"
            live = LiveSession(replace(settings, upstreams=store.enabled_upstreams()),
                               data_dir=tmp_path / "data")

            async def scenario():
                async with Client(live.front) as client:
                    return await client.call_tool("github_get_commit", {
                        "owner": "demo", "repo": "shop", "sha": SHA})

            commit = asyncio_run(scenario())
            assert commit.content[0].text
            _assert_only_read_token_upstream(log, gateway_log, caller=False)
            # With no caller token the proxy attached no credential.
            receipts = _github_receipts(tmp_path / "evidence")
            assert receipts, "no GitHub call receipt recorded"
            for record in receipts:
                assert record["credentials"] == [{"kind": "none", "fingerprint": "none"}], record
        finally:
            if live is not None:
                live.close()
            store.close()