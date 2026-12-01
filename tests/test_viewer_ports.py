from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import os
import secrets
import select
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from fastmcp import Client

ROOT = Path(__file__).resolve().parents[1]
ENV = {**os.environ, "FASTMCP_LOG_LEVEL": "CRITICAL"}


@contextlib.contextmanager
def occupied_ports(count=1):
    for _ in range(20):
        with contextlib.ExitStack() as stack:
            base = 10000 + secrets.randbelow(10000)
            first = stack.enter_context(socket.socket())
            try:
                # Stay below OS ephemeral ports so upstream client sockets cannot take the next port.
                first.bind(("127.0.0.1", base))
                first.listen()
                for port in range(base + 1, base + max(count, 2)):
                    sock = stack.enter_context(socket.socket())
                    sock.bind(("127.0.0.1", port))
                    if port < base + count:
                        sock.listen()
                    else:
                        sock.close()
            except OSError:
                continue
            yield base
            return
    raise RuntimeError("could not reserve random adjacent ports")


@pytest.fixture
def config(tmp_path):
    cfg = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    cfg["mappings"] = str(ROOT / "mappings")
    cfg["evidence_root"] = str(tmp_path / "evidence")
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return path


def cli_command(base, *args, failure=None):
    bootstrap = (
        "import sys; from karto import cli, viewer; "
        f"viewer.DEFAULT_VIEWER_PORT = {base}; "
    )
    if failure == "bind":
        bootstrap += (
            "viewer._QuietHTTPServer = lambda *a, **kw: "
            "(_ for _ in ()).throw(PermissionError(13, 'Permission denied')); "
        )
    elif failure == "start":
        bootstrap += (
            "viewer.ViewerServer.start = lambda self: "
            "(_ for _ in ()).throw(RuntimeError('thread start failed')); "
        )
    return [sys.executable, "-c", bootstrap + "sys.exit(cli.main(sys.argv[1:]))", *args]


@contextlib.contextmanager
def stdio_proxy(tmp_path, config, base, *, explicit=False, failure=None):
    args = ["serve", "--stdio", "--config", str(config),
            "--data-dir", str(tmp_path / "data")]
    if explicit:
        args += ["--viewer-port", str(base)]
    stderr_path = tmp_path / "stderr"
    with stderr_path.open("w") as stderr:
        proc = subprocess.Popen(
            cli_command(base, *args, failure=failure),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
            text=True, bufsize=1, env=ENV,
        )
        try:
            yield proc, stderr_path
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=10)
            remaining = proc.stdout.read()
            proc.stdout.close()
            assert remaining == "", "non-protocol output on MCP stdout"


def mcp_request(proc, request):
    proc.stdin.write(json.dumps(request) + "\n")
    proc.stdin.flush()
    assert select.select([proc.stdout], [], [], 30)[0], "no MCP response"
    line = proc.stdout.readline()
    assert line, f"proxy exited with code {proc.poll()}"
    return json.loads(line)


def initialize_and_list_tools(proc):
    response = mcp_request(proc, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "viewer-port-regression", "version": "1"},
        },
    })
    assert response["id"] == 1 and "serverInfo" in response["result"]
    proc.stdin.write(json.dumps({
        "jsonrpc": "2.0", "method": "notifications/initialized",
    }) + "\n")
    proc.stdin.flush()
    response = mcp_request(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert response["id"] == 2
    tools = {tool["name"] for tool in response["result"]["tools"]}
    assert {"graph_path", "github_get_commit", "kubernetes_pods_list"} <= tools


@pytest.mark.parametrize("occupied_count", [1, 11])
def test_stdio_busy_default_falls_back_and_connections_write_works(
    tmp_path, config, occupied_count,
):
    with occupied_ports(occupied_count) as base:
        with stdio_proxy(tmp_path, config, base) as (proc, stderr_path):
            initialize_and_list_tools(proc)
            stderr = stderr_path.read_text()
            line = next(line for line in stderr.splitlines()
                        if line.startswith("Session viewer: "))
            url = line.removeprefix("Session viewer: ")
            port = int(url.rsplit(":", 1)[1].rstrip("/"))
            if occupied_count == 1:
                assert port == base + 1
            else:
                assert port > 0 and port not in range(base, base + 11)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("GET", "/")
                response = conn.getresponse()
                assert response.status == 200
                assert b"<!DOCTYPE html>" in response.read()
                payload = json.dumps({"name": "github", "enabled": False})
                conn.request("POST", "/api/connections/settings", body=payload,
                             headers={"Content-Type": "application/json",
                                      "Host": f"127.0.0.1:{port}",
                                      "Origin": url.rstrip("/")})
                response = conn.getresponse()
                body = response.read()
                assert response.status == 200, body
                tile = next(tile for tile in json.loads(body)["tiles"]
                            if tile["name"] == "github")
                assert tile["enabled"] is False
                conn.request("POST", "/api/connections/settings", body=payload,
                             headers={"Content-Type": "application/json",
                                      "Host": f"127.0.0.1:{base}",
                                      "Origin": f"http://127.0.0.1:{base}"})
                response = conn.getresponse()
                assert response.status == 403
                response.read()
            finally:
                conn.close()
            assert "continuing without viewer" not in stderr
        assert proc.returncode == 0


def test_stdio_explicit_busy_viewer_warns_without_polluting_stdout(tmp_path, config):
    with occupied_ports() as base:
        with stdio_proxy(tmp_path, config, base, explicit=True) as (proc, stderr_path):
            initialize_and_list_tools(proc)
            stderr = stderr_path.read_text()
            assert "Address already in use" in stderr
            assert "continuing without viewer" in stderr
            assert "Session viewer:" not in stderr
        assert proc.returncode == 0


@pytest.mark.parametrize("failure", ["bind", "start"])
def test_stdio_other_viewer_failures_keep_mcp_running(tmp_path, config, failure):
    with stdio_proxy(tmp_path, config, 0, failure=failure) as (proc, stderr_path):
        initialize_and_list_tools(proc)
        stderr = stderr_path.read_text()
        assert "continuing without viewer" in stderr
        assert "Session viewer:" not in stderr
    assert proc.returncode == 0


def test_http_explicit_busy_viewer_keeps_mcp_running(tmp_path, config):
    with occupied_ports() as base:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            proxy_port = sock.getsockname()[1]
        stderr_path = tmp_path / "stderr"
        with stderr_path.open("w") as stderr:
            proc = subprocess.Popen(
                cli_command(base, "serve", "--http", "--config", str(config),
                            "--data-dir", str(tmp_path / "data"),
                            "--port", str(proxy_port), "--viewer-port", str(base)),
                stdout=subprocess.PIPE, stderr=stderr, text=True, env=ENV,
            )
            try:
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    assert proc.poll() is None, stderr_path.read_text()
                    try:
                        with socket.create_connection(("127.0.0.1", proxy_port), timeout=0.2):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    pytest.fail("MCP HTTP listener did not start")

                async def list_tools():
                    async with Client(f"http://127.0.0.1:{proxy_port}/mcp") as client:
                        return await client.list_tools()

                assert "graph_path" in {tool.name for tool in asyncio.run(list_tools())}
                assert "continuing without viewer" in stderr_path.read_text()
                assert "Session viewer:" not in stderr_path.read_text()
            finally:
                proc.terminate()
                proc.communicate(timeout=15)


def test_busy_mcp_http_port_is_still_a_hard_error(tmp_path, config):
    with occupied_ports() as base:
        proc = subprocess.run(
            cli_command(base, "serve", "--http", "--config", str(config),
                        "--data-dir", str(tmp_path / "data"),
                        "--port", str(base), "--no-viewer"),
            capture_output=True, text=True, timeout=30, env=ENV,
        )
    assert proc.returncode != 0


@pytest.mark.parametrize("scenario", ["default", "explicit", "bind", "start"])
def test_demo_viewer_collision_or_failure_does_not_stop_replay(tmp_path, config, scenario):
    with occupied_ports() as base:
        args = ["demo", "--config", str(config), "--step-delay", "0", "--exit"]
        if scenario == "explicit":
            args += ["--viewer-port", str(base)]
        elif scenario == "start":
            args += ["--viewer-port", "0"]
        proc = subprocess.run(
            cli_command(base, *args, failure=scenario),
            capture_output=True, text=True, timeout=90, env=ENV,
        )
        assert proc.returncode == 0, proc.stderr
        if scenario == "default":
            assert f"Session viewer: http://127.0.0.1:{base + 1}/" in proc.stdout
        else:
            assert "Session viewer:" not in proc.stdout
            assert "continuing without viewer" in proc.stderr
    assert "DEMO OK" in proc.stdout
