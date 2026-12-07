"""Phase 3a: the read-only session viewer on :8765.

The graph is thread-affine, so these tests read it the way production does:
the owner thread runs an event loop and the viewer schedules snapshot reads
onto it, while HTTP requests come from another thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import io
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

from karto.config import build_runtime
from karto.demo import run_demo
from karto.viewer import ViewerServer

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(port: int, method: str, path: str, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def _seed_graph(runtime) -> None:
    """Two Pods with different ImageTags, one shared ToolCall, one join edge."""
    graph = runtime.graph
    graph.upsert_tool_call(
        "c1",
        src_server="kubernetes",
        src_tool="pods_list",
        called_at="2026-11-15T10:00:00Z",
        mapping_rev="rev1",
    )
    graph.upsert_node("Pod", "shop/one", {"name": "one", "namespace": "shop"})
    graph.upsert_node("Pod", "shop/two", {"name": "two", "namespace": "shop"})
    graph.upsert_node("ImageTag", "tag-one", {"tag": "tag-one"})
    graph.upsert_node("ImageTag", "tag-two", {"tag": "tag-two"})
    graph.upsert_edge("Pod", "shop/one", "ImageTag", "tag-one", "RUNS_IMAGE", "c1")
    graph.upsert_edge("Pod", "shop/two", "ImageTag", "tag-two", "RUNS_IMAGE", "c1")
    graph.observe("c1", "Pod", "shop/one")
    graph.observe("c1", "Pod", "shop/two")


@contextlib.contextmanager
def _serving(runtime, port: int = 0):
    """Viewer up, owner-thread loop pumping; ``run_client(fn)`` executes
    ``fn(port)`` on a worker thread while reads land on the owner loop."""
    server = ViewerServer(runtime, port=port)
    server.start()
    errors: list[BaseException] = []

    def run_client(fn):
        def target():
            try:
                fn(server.address[1])
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=target)

        async def pump():
            server.reader.attach_loop(asyncio.get_running_loop())
            worker.start()
            while worker.is_alive():
                await asyncio.sleep(0.02)

        asyncio.run(pump())
        worker.join()
        if errors:
            raise errors[0]

    try:
        yield server, run_client
    finally:
        server.stop()


@pytest.mark.parametrize(
    "command, target", [("demo", "demo.run_demo"), ("serve", "serve.run_serve")]
)
def test_cli_defaults_to_automatic_viewer_port_on_localhost(monkeypatch, command, target):
    import importlib

    from karto import cli

    module_name, func = target.split(".")
    module = importlib.import_module(f"karto.{module_name}")
    seen: dict = {}
    monkeypatch.setattr(module, func, lambda *a, **kw: seen.update(kw) or 0)
    assert cli.main([command]) == 0
    assert (seen["viewer_host"], seen["viewer_port"]) == ("127.0.0.1", None)
    assert seen["no_viewer"] is False


def test_viewer_default_host_listens_on_loopback_only(tmp_path):
    import inspect

    defaults = inspect.signature(ViewerServer).parameters
    assert (defaults["host"].default, defaults["port"].default) == ("127.0.0.1", 8765)
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        server = ViewerServer(runtime, port=0)  # default host, random port
        try:
            host, port = server.address
            assert host == "127.0.0.1" and port != 0
            assert server.httpd.socket.getsockname()[0] == "127.0.0.1"
        finally:
            server.stop()
    finally:
        runtime.close()


def test_viewer_serves_page_and_snapshot_with_edge_endpoints(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    _seed_graph(runtime)
    try:
        with _serving(runtime) as (server, run_client):
            def checks(port):
                status, headers, body = _request(port, "GET", "/")
                assert status == 200
                assert headers["Content-Type"].startswith("text/html")
                assert b"<!DOCTYPE html>" in body

                # The page header's self-hosted fonts and favicon are served live.
                for asset, ctype in (
                    ("/assets/fonts/instrument-sans-latin.woff2", "font/woff2"),
                    ("/assets/fonts/geist-mono-latin.woff2", "font/woff2"),
                    ("/assets/favicon.svg", "image/svg+xml"),
                ):
                    status, headers, asset_body = _request(port, "GET", asset)
                    assert status == 200, asset
                    assert headers["Content-Type"] == ctype
                    assert asset_body
                status, _, _ = _request(port, "GET", "/assets/fonts/OFL-Geist.txt")
                assert status == 404

                status, headers, body = _request(port, "GET", "/api/graph")
                assert status == 200
                assert headers["Content-Type"].startswith("application/json")
                snap = json.loads(body)
                assert snap["session_id"] == runtime.run_id
                assert snap["node_count"] == len(snap["nodes"]) == 5
                assert snap["edge_count"] == len(snap["edges"]) == 4
                assert "truncated" in snap and "join_stats" in snap
                assert "last_answer" in snap
                # Every edge endpoint resolves to exactly one exported node.
                exported = {
                    (node["labels"][0], node["props"]["key"])
                    for node in snap["nodes"]
                }
                runs = [e for e in snap["edges"] if e["type"] == "RUNS_IMAGE"]
                assert len(runs) == 2
                for edge in snap["edges"]:
                    assert (edge["from"]["type"], edge["from"]["key"]) in exported
                    assert (edge["to"]["type"], edge["to"]["key"]) in exported
                pairs = {
                    (e["from"]["key"], e["to"]["key"]) for e in runs
                }
                assert pairs == {
                    ("shop/one", "tag-one"),
                    ("shop/two", "tag-two"),
                }
                assert all("call_ids" in e["props"] for e in runs)

                status, _, _ = _request(port, "GET", "/nope")
                assert status == 404

            run_client(checks)
    finally:
        runtime.close()


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_viewer_refuses_every_write_method(tmp_path, method):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        with _serving(runtime) as (server, run_client):
            def checks(port):
                for path in ("/", "/api/graph"):
                    status, headers, body = _request(
                        port, method, path, body=b'{"x": 1}'
                    )
                    assert status == 405
                    assert headers.get("Allow") == "GET"
                    assert b"read-only" in body

            run_client(checks)
    finally:
        runtime.close()


def test_xss_property_is_data_and_page_renders_with_textcontent(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    payload = "<script>alert('xss')</script>"
    runtime.graph.upsert_node(
        "Pod", "shop/" + payload, {"name": payload, "namespace": "shop"}
    )
    try:
        with _serving(runtime) as (server, run_client):
            def checks(port):
                status, headers, body = _request(port, "GET", "/api/graph")
                assert status == 200
                assert headers["Content-Type"].startswith("application/json")
                snap = json.loads(body)
                # The planted string travels as JSON data, never as markup.
                assert any(
                    payload in json.dumps(node) for node in snap["nodes"]
                )
                status, _, page = _request(port, "GET", "/")
                text = page.decode("utf-8")
                assert "textContent" in text
                for unsafe in (
                    "innerHTML",
                    "insertAdjacentHTML",
                    "document.write",
                    "eval(",
                ):
                    assert unsafe not in text

            run_client(checks)
    finally:
        runtime.close()


def test_demo_with_viewer_serves_snapshot_during_run_then_exits_zero(tmp_path):
    port = _free_port()
    result: dict[str, int] = {}
    buffer = io.StringIO()

    def demo_thread():
        with contextlib.redirect_stdout(buffer):
            result["code"] = run_demo(
                ROOT / "proxy.yaml",
                evidence_root=tmp_path,
                viewer_port=port,
                no_viewer=False,
                step_delay=0.2,
                exit_after=True,
            )

    worker = threading.Thread(target=demo_thread)
    worker.start()
    saw_nodes = False
    saw_edge_endpoints = False
    deadline = time.monotonic() + 90
    try:
        while time.monotonic() < deadline and worker.is_alive():
            try:
                status, _, body = _request(port, "GET", "/api/graph")
            except OSError:
                time.sleep(0.1)
                continue
            if status == 200:
                snap = json.loads(body)
                if snap["node_count"] > 0:
                    saw_nodes = True
                    exported = {
                        (n["labels"][0], n["props"]["key"]) for n in snap["nodes"]
                    }
                    if snap["edges"] and all(
                        (e["from"]["type"], e["from"]["key"]) in exported
                        and (e["to"]["type"], e["to"]["key"]) in exported
                        for e in snap["edges"]
                    ):
                        saw_edge_endpoints = True
                    break
            time.sleep(0.1)
    finally:
        worker.join(timeout=90)
    assert not worker.is_alive(), "demo with --exit did not terminate"
    assert saw_nodes, "viewer never served a non-empty graph during the demo"
    assert saw_edge_endpoints
    assert result["code"] == 0
    out = buffer.getvalue()
    assert "DEMO OK" in out
    assert f"Session viewer: http://127.0.0.1:{port}/" in out


def test_serve_http_runs_viewer_and_sigterm_still_writes_stats(tmp_path):
    cfg = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    cfg["mappings"] = str(ROOT / "mappings")
    cfg["evidence_root"] = str(tmp_path / "evidence")
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    proxy_port = _free_port()
    viewer_port = _free_port()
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
            str(config),
            "--http",
            "--port",
            str(proxy_port),
            "--viewer-port",
            str(viewer_port),
            "--data-dir",
            str(tmp_path / "data"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        ready = False
        while time.monotonic() < deadline:
            try:
                status, _, body = _request(viewer_port, "GET", "/api/graph")
                if status == 200:
                    snap = json.loads(body)
                    assert snap["node_count"] == 0
                    ready = True
                    break
            except OSError:
                pass
            time.sleep(0.2)
        assert ready, "serve never started the viewer"
        status, _, body = _request(viewer_port, "GET", "/")
        assert status == 200 and b"<!DOCTYPE html>" in body
        status, _, _ = _request(viewer_port, "POST", "/api/graph", body=b"{}")
        assert status == 405
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            _, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, stderr = proc.communicate()
            raise
    assert f"http://127.0.0.1:{viewer_port}/" in stderr
    sessions = list((tmp_path / "evidence").iterdir())
    assert len(sessions) == 1
    assert (sessions[0] / "join_stats.jsonl").exists()
    checked = json.loads((sessions[0] / "checked.json").read_text())
    assert checked["node_counts"] == {} and checked["tool_calls"] == []
    assert checked["started_at"] <= checked["ended_at"]