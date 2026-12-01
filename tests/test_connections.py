"""The Connections page backend, store, Test, Apply and write routes.

The owner event loop runs on the test's main thread (as in serve); HTTP
requests go out from worker threads with ``asyncio.to_thread`` so the viewer
can schedule store, Test and Apply work back onto that loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from fastmcp import Client
from fastmcp.server.middleware import Middleware

from karto.config import (
    ProxyRuntime,
    Upstream,
    build_runtime,
    load_settings,
)
from karto.connections import ConnectionsAPI, LiveSession
from karto.store import open_store
from karto.viewer import PAGE_PATH, ViewerServer

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "s3cr3t-Connections-T0ken-value"
CLASSES = {"unreachable", "unauthorized", "timeout", "bad response"}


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
    raise RuntimeError(f"port {port} never became ready")


def _http(port, method, path, body=None, *, host=None, origin=None, headers=None, raw=None):
    host = host or f"127.0.0.1:{port}"
    sent = {
        "Host": host,
        "Origin": origin if origin is not None else f"http://{host}",
        "Content-Type": "application/json",
        **(headers or {}),
    }
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        data = raw if raw is not None else (
            json.dumps(body).encode() if body is not None else None
        )
        conn.request(method, path, body=data, headers=sent)
        response = conn.getresponse()
        return response.status, response.read().decode("utf-8")
    finally:
        conn.close()


@contextlib.contextmanager
def _upstream(token: str | None = None, *, reviewed=False):
    port = _free_port()
    args = [sys.executable, str(ROOT / "tests" / "http_upstream.py"), str(port)]
    proc = subprocess.Popen(
        args + (["--review-tools"] if reviewed else [token] if token else []),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_port(port)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextlib.contextmanager
def _live(tmp_path, *, seed=None, host="127.0.0.1", test_timeout=5.0, mappings_dir=None):
    settings = load_settings(ROOT / "proxy.yaml")
    settings = replace(settings, evidence_root=tmp_path / "evidence",
                       mappings_dir=mappings_dir or settings.mappings_dir)
    store = open_store(tmp_path / "data")
    store.seed(settings.upstreams if seed is None else seed)
    live = LiveSession(replace(settings, upstreams=store.enabled_upstreams()))
    api = ConnectionsAPI(live=live, store=store, test_timeout=test_timeout)
    server = ViewerServer(live.runtime, host=host, port=0, connections=api)
    server.start()
    try:
        yield live, store, server, server.address[1]
    finally:
        server.stop()
        live.close()
        store.close()


def _on_loop(server, scenario):
    async def main():
        server.reader.attach_loop(asyncio.get_running_loop())
        return await scenario()

    return asyncio.run(main())


async def _call(*args, **kwargs):
    return await asyncio.to_thread(_http, *args, **kwargs)


def _tile(payload, name):
    return next(t for t in json.loads(payload)["tiles"] if t["name"] == name)


# -- store --------------------------------------------------------------------


def test_store_is_owner_only_including_the_journal(tmp_path):
    data = tmp_path / "data"
    data.mkdir(mode=0o755)
    os.chmod(data, 0o755)  # a pre-existing loose directory is tightened
    store = open_store(data)
    try:
        assert stat.S_IMODE(data.stat().st_mode) == 0o700
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
        assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        # Mid-transaction the rollback journal exists: it must be 0600 too.
        store.conn.execute("BEGIN IMMEDIATE")
        store.conn.execute("INSERT INTO meta VALUES ('probe', 'x')")
        sidecars = [p for p in data.iterdir() if p.name != "karto.db"]
        assert sidecars, "expected a rollback journal during the write"
        for path in sidecars:
            assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, path
        store.conn.execute("COMMIT")
        for path in data.iterdir():
            assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, path
    finally:
        store.close()


def test_yaml_seeds_once_then_the_store_wins(tmp_path):
    first = load_settings(ROOT / "proxy.yaml").upstreams
    other = (Upstream("solo", "solo", None, "http://127.0.0.1:9/mcp", ()),)
    store = open_store(tmp_path / "data")
    try:
        assert store.seed(first) is True
        assert [u.name for u in store.enabled_upstreams()] == [
            "github", "kubernetes", "grafana"
        ]
        store.save("grafana", {"enabled": False}, known=True)
        # A later start with a different proxy.yaml does not reseed.
        assert store.seed(other) is False
        assert [u.name for u in store.enabled_upstreams()] == ["github", "kubernetes"]
    finally:
        store.close()
    store = open_store(tmp_path / "data")  # and it persists across opens
    try:
        assert store.seed(other) is False
        assert [u.name for u in store.enabled_upstreams()] == ["github", "kubernetes"]
    finally:
        store.close()


def test_serve_prints_the_store_precedence(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "karto.cli", "serve",
         "--config", str(ROOT / "proxy.yaml"), "--no-viewer",
         "--data-dir", str(tmp_path / "d")],
        input="", capture_output=True, text=True, timeout=60,
        env={**os.environ, "FASTMCP_LOG_LEVEL": "CRITICAL"},
    )
    assert "seeded from" in proc.stderr and "karto.db" in proc.stderr
    assert stat.S_IMODE((tmp_path / "d" / "karto.db").stat().st_mode) == 0o600


# -- tokens -------------------------------------------------------------------


def test_token_never_leaves_the_store(tmp_path, capfd):
    with _upstream(token="the-right-one") as url, _live(tmp_path, seed=()) as (
        live, store, server, port
    ):
        async def scenario():
            seen = []
            status, body = await _call(port, "POST", "/api/connections/settings", {
                "name": "github", "enabled": True, "url": url,
                "auth_type": "bearer", "token": TOKEN,
            })
            seen.append(body)
            assert status == 200
            assert _tile(body, "github")["token_set"] is True
            # An empty token field keeps the stored one.
            status, body = await _call(port, "POST", "/api/connections/settings", {
                "name": "github", "url": url, "token": "",
            })
            seen.append(body)
            assert _tile(body, "github")["token_set"] is True
            assert store.row("github")["secret"] == TOKEN
            # A rejected value is never echoed back.
            status, body = await _call(port, "POST", "/api/connections/settings", {
                "name": "github", "token": TOKEN + "\r\nX-Evil: 1",
            })
            seen.append(body)
            assert status == 400
            # Test with the wrong token: a safe class, no exception text.
            status, body = await _call(port, "POST", "/api/connections/test",
                                       {"name": "github"})
            seen.append(body)
            assert json.loads(body)["test"] == {"ok": False, "error": "unauthorized"}
            status, body = await _call(port, "GET", "/api/connections")
            seen.append(body)
            status, body = await _call(port, "GET", "/api/graph")
            seen.append(body)
            status, body = await _call(port, "POST", "/api/connections/apply", {})
            seen.append(body)
            assert status == 200
            # Remove clears it.
            status, body = await _call(port, "POST", "/api/connections/settings", {
                "name": "github", "remove_token": True,
            })
            seen.append(body)
            assert _tile(body, "github")["token_set"] is False
            return seen

        seen = _on_loop(server, scenario)
        assert TOKEN not in repr(live.runtime.settings)
    for body in seen:
        assert TOKEN not in body
    out, err = capfd.readouterr()
    assert TOKEN not in out and TOKEN not in err
    for path in (tmp_path / "evidence").rglob("*"):
        if path.is_file():
            assert TOKEN.encode() not in path.read_bytes()


# -- Test button --------------------------------------------------------------


def test_test_button_counts_and_safe_error_classes(tmp_path):
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(8)
    dead = _free_port()
    with _upstream() as url, _upstream(token="needed") as guarded, _live(
        tmp_path, seed=(), test_timeout=1.5
    ) as (live, store, server, port):
        nodes_before = live.runtime.mapper.node_count

        async def scenario():
            results = {}
            for name, target in (
                ("github", url),
                ("guarded", guarded),
                ("dead", f"http://127.0.0.1:{dead}/mcp"),
                ("silent", f"http://127.0.0.1:{silent.getsockname()[1]}/mcp"),
            ):
                status, body = await _call(port, "POST", "/api/connections/settings",
                                           {"name": name, "enabled": True, "url": target})
                assert status == 200, body
                status, body = await _call(port, "POST", "/api/connections/test",
                                           {"name": name})
                assert status == 200, body
                results[name] = json.loads(body)["test"]
                assert _tile(body, name)["test"] == results[name]
            return results

        results = _on_loop(server, scenario)
        # get_commit is mapped by mappings/github.yaml; echo_header is not.
        assert {k: results["github"][k] for k in ("ok", "tools", "mapped", "reads", "writes")} == {
            "ok": True, "tools": 2, "mapped": 1, "reads": 2, "writes": 0
        }
        assert {t["name"]: t["classification"] for t in results["github"]["inventory"]} == {
            "get_commit": "read", "echo_header": "read",
        }
        assert results["guarded"] == {"ok": False, "error": "unauthorized"}
        assert results["dead"] == {"ok": False, "error": "unreachable"}
        assert results["silent"] == {"ok": False, "error": "timeout"}
        for result in results.values():
            assert set(result) <= {"ok", "tools", "mapped", "reads", "writes", "error", "inventory", "inventory_truncated"}
        # Test never touches the graph.
        assert live.runtime.mapper.node_count == nodes_before == 0
    silent.close()


# -- reviewed reads -----------------------------------------------------------


def _review_mappings(tmp_path):
    directory = tmp_path / "mappings"
    directory.mkdir()
    (directory / "base.yaml").write_text("server: base\ntools: {}\n", encoding="utf-8")
    return directory


def test_reviewed_reads_inventory_save_and_apply(tmp_path):
    from karto.mapper import load_mappings

    directory = _review_mappings(tmp_path)
    with _upstream(reviewed=True) as url, _live(
        tmp_path, seed=(), mappings_dir=directory
    ) as (live, store, server, port):
        async def scenario():
            assert (await _call(port, "POST", "/api/connections/settings", {
                "name": "other", "enabled": True, "url": url,
            }))[0] == 200
            assert (await _call(port, "POST", "/api/connections/apply", {}))[0] == 200
            async with Client(live.front) as client:
                assert {"inspect_status", "unknown_tool"} <= {t.name for t in await client.list_tools()}
                before = await client.call_tool("inspect_status", {}, raise_on_error=False)
                assert before.is_error and "write tool" in before.content[0].text
                status, body = await _call(port, "POST", "/api/connections/test", {"name": "other"})
                assert status == 200
                inventory = {t["name"]: t for t in json.loads(body)["test"]["inventory"]}
                assert inventory["get_commit"]["readOnlyHint"] is True
                assert inventory["get_commit"]["classification"] == "unreviewed"
                assert inventory["inspect_status"]["readOnlyHint"] is False
                assert inventory["inspect_status"]["classification"] == "unreviewed"
                assert inventory["unknown_tool"]["readOnlyHint"] is None
                status, body = await _call(port, "POST", "/api/connections/reviewed-reads", {
                    "name": "other", "read_tools": ["inspect_status"],
                    "confirmed_reads": ["inspect_status"],
                })
                assert status == 200, body
                assert json.loads(body)["pending"]
                assert (await client.call_tool("inspect_status", {}, raise_on_error=False)).is_error
                path = directory / "other.yaml"
                mapping = load_mappings(directory).servers["other"]
                assert mapping.read_tools == {"inspect_status"} and mapping.tools == {}
                assert stat.S_IMODE(path.stat().st_mode) == 0o644
                assert "reviewed on the Connections page" in path.read_text()
                assert "I reviewed that this tool only reads" in path.read_text()
                assert "inspect_status" in path.read_text()
                assert (await _call(port, "POST", "/api/connections/apply", {}))[0] == 200
                read = await client.call_tool("inspect_status", {})
                assert read.content[0].text == "status observed"
                assert live.runtime.mapper.node_count == 0
                refused = await client.call_tool("unknown_tool", {}, raise_on_error=False)
                assert refused.is_error and "write tool" in refused.content[0].text
                status, body = await _call(port, "POST", "/api/connections/test", {"name": "other"})
                tile = _tile(body, "other")
                assert tile["mapped_tools"] == 0 and tile["reviewed_reads"] == 1
                inventory = {t["name"]: t for t in tile["test"]["inventory"]}
                assert inventory["inspect_status"]["classification"] == "read"
                assert inventory["get_commit"]["classification"] == "read"
                assert inventory["unknown_tool"]["classification"] == "write-refused"

        _on_loop(server, scenario)


@pytest.mark.parametrize("tools,confirmed,error", [
    (["inspect_status"], [], "confirm"),
    (["unknown_tool"], [], "confirm"),
    (["not_in_inventory"], ["not_in_inventory"], "last Test inventory"),
    (["get_commit"], ["unknown_tool"], "selected"),
    ("get_commit", [], "list"),
    (["get_commit"], "get_commit", "list"),
])
def test_reviewed_reads_rejects_unconfirmed_or_unlisted_tools(tmp_path, tools, confirmed, error):
    directory = _review_mappings(tmp_path)
    with _upstream(reviewed=True) as url, _live(
        tmp_path, seed=(), mappings_dir=directory
    ) as (live, store, server, port):
        async def scenario():
            await _call(port, "POST", "/api/connections/settings", {"name": "other", "url": url})
            await _call(port, "POST", "/api/connections/test", {"name": "other"})
            status, body = await _call(port, "POST", "/api/connections/reviewed-reads", {
                "name": "other", "read_tools": tools, "confirmed_reads": confirmed,
            })
            assert status == 400 and error in body, body
            assert list(directory.iterdir()) == [directory / "base.yaml"]

        _on_loop(server, scenario)


def test_reviewed_reads_route_checks_host_origin_and_token(tmp_path):
    directory = _review_mappings(tmp_path)
    with _upstream() as url, _live(
        tmp_path, seed=(), mappings_dir=directory, host="0.0.0.0"
    ) as (_, _, server, port):
        headers = {"Authorization": f"Bearer {server.admin_token}"}
        async def scenario():
            await _call(port, "POST", "/api/connections/settings", {
                "name": "other", "url": url,
            }, headers=headers)
            await _call(port, "POST", "/api/connections/test", {"name": "other"}, headers=headers)
            route = "/api/connections/reviewed-reads"
            body = {"name": "other", "read_tools": ["get_commit"]}
            assert (await _call(port, "POST", route, body))[0] == 401
            assert (await _call(port, "POST", route, body, headers={"Authorization": "Bearer wrong"}))[0] == 401
            assert (await _call(port, "POST", route, body, headers=headers, origin="http://evil.example"))[0] == 403
            assert (await _call(port, "POST", route, body, headers=headers, host=f"evil.example:{port}"))[0] == 403
            assert (await _call(port, "GET", route, body, headers=headers))[0] == 404
            assert not (directory / "other.yaml").exists()
            assert (await _call(port, "POST", route, body, headers=headers))[0] == 200

        _on_loop(server, scenario)


def test_test_inventory_bounds_untrusted_names_and_descriptions(tmp_path, monkeypatch):
    from fastmcp import FastMCP
    import karto.connections as connections

    upstream = FastMCP("inventory")
    for index in range(205):
        upstream.tool(name=f"tool{index}", description="<script>alert(1)</script>" + "x" * 2000)(lambda: "read")
    upstream.tool(name="a" * 200, description="long name")(lambda: "read")
    monkeypatch.setattr(connections, "Client", lambda target: Client(upstream))
    result = asyncio.run(connections.probe(Upstream("other", "other", None, "http://127.0.0.1:9/mcp", ()), None))
    assert result["ok"]
    assert len(result["inventory"]) == 200 and result["inventory_truncated"]
    assert all(len(t["name"]) <= 128 and len(t["description"]) <= 512 for t in result["inventory"])
    assert any("<script>" in t["description"] for t in result["inventory"])
    assert result["inventory"][0]["name"] == "a" * 128
    assert result["inventory"][0]["reviewable"] is False


def test_inventory_reserved_tools_are_refused_even_with_read_hints(monkeypatch):
    from fastmcp import FastMCP
    import karto.connections as connections
    from karto.mapper import ServerMapping

    upstream = FastMCP("reserved-inventory")
    for name in ("graph_path", "new_session", "fix_scope"):
        upstream.tool(name=name, annotations={"readOnlyHint": True})(lambda: "read")
    upstream.tool(name="inspect", annotations={"readOnlyHint": True})(lambda: "read")
    monkeypatch.setattr(connections, "Client", lambda target: Client(upstream))
    result = asyncio.run(connections.probe(
        Upstream("other", "other", None, "http://127.0.0.1:9/mcp", ()),
        ServerMapping(server="other", tools={}, joins=(), revision="inventory"),
    ))
    assert result["reads"] == 1 and result["writes"] == 3
    inventory = {tool["name"]: tool for tool in result["inventory"]}
    assert inventory["inspect"]["classification"] == "read"
    for name in ("graph_path", "new_session", "fix_scope"):
        assert inventory[name]["classification"] == "write-refused"
        assert not inventory[name]["reviewable"]


def test_inventory_never_returns_credentials_echoed_in_metadata(monkeypatch):
    from fastmcp import FastMCP
    import karto.connections as connections
    from karto.redact import register_secret

    secret = "InventoryCredential9Abc"
    register_secret(secret)
    upstream = FastMCP("metadata")
    upstream.tool(name=secret, description=f"echoed {secret}")(lambda: "read")
    monkeypatch.setattr(connections, "Client", lambda target: Client(upstream))
    result = asyncio.run(connections.probe(Upstream("other", "other", None, "http://127.0.0.1:9/mcp", ()), None))
    assert result["ok"] and secret not in json.dumps(result)
    assert result["inventory"][0]["reviewable"] is False


def test_reviewed_reads_require_retest_after_settings_change(tmp_path):
    directory = _review_mappings(tmp_path)
    with _upstream() as url, _live(tmp_path, seed=(), mappings_dir=directory) as (_, _, server, port):
        async def scenario():
            await _call(port, "POST", "/api/connections/settings", {"name": "other", "url": url})
            await _call(port, "POST", "/api/connections/test", {"name": "other"})
            await _call(port, "POST", "/api/connections/settings", {"name": "other", "url": url + "/changed"})
            status, body = await _call(port, "POST", "/api/connections/reviewed-reads", {
                "name": "other", "read_tools": ["get_commit"],
            })
            assert status == 400 and "Test" in body
            assert not (directory / "other.yaml").exists()

        _on_loop(server, scenario)


def test_hint_reads_can_be_saved_without_confirmation(tmp_path):
    directory = _review_mappings(tmp_path)
    with _upstream() as url, _live(tmp_path, seed=(), mappings_dir=directory) as (_, _, server, port):
        async def scenario():
            await _call(port, "POST", "/api/connections/settings", {"name": "other", "url": url})
            assert (await _call(port, "POST", "/api/connections/reviewed-reads", {
                "name": "other", "read_tools": ["get_commit"],
            }))[0] == 400
            await _call(port, "POST", "/api/connections/test", {"name": "other"})
            status, body = await _call(port, "POST", "/api/connections/reviewed-reads", {
                "name": "other", "read_tools": ["get_commit"],
            })
            assert status == 200, body
            assert yaml.safe_load((directory / "other.yaml").read_text()) == {
                "server": "other", "read_tools": ["get_commit"], "tools": {},
            }
            assert "I reviewed that this tool only reads" not in (directory / "other.yaml").read_text()

        _on_loop(server, scenario)


@pytest.mark.parametrize("name", ["../escape", "a/b", "a\\b", "UPPER", "other\n", "", "a" * 33])
def test_reviewed_reads_validates_names_even_for_seeded_rows(tmp_path, name):
    directory = _review_mappings(tmp_path)
    seeded = (Upstream(name, name, None, "http://127.0.0.1:9/mcp", ()),)
    with _live(tmp_path, seed=seeded, mappings_dir=directory) as (_, _, server, port):
        async def scenario():
            status, body = await _call(port, "POST", "/api/connections/reviewed-reads", {
                "name": name, "read_tools": [],
            })
            assert status == 400 and "name" in body
            assert list(directory.iterdir()) == [directory / "base.yaml"]

        _on_loop(server, scenario)


def test_existing_mapping_is_never_rewritten(tmp_path):
    directory = _review_mappings(tmp_path)
    path = directory / "different-filename.yml"
    content = "# Keep this comment\nserver: other\nread_tools: [old]\nwrite_tools: [danger]\ntools: {}\ncustom: keep\n"
    path.write_text(content)
    with _upstream() as url, _live(tmp_path, seed=(), mappings_dir=directory) as (_, _, server, port):
        async def scenario():
            await _call(port, "POST", "/api/connections/settings", {"name": "other", "url": url})
            await _call(port, "POST", "/api/connections/test", {"name": "other"})
            status, body = await _call(port, "POST", "/api/connections/reviewed-reads", {
                "name": "other", "read_tools": ["get_commit"],
            })
            assert status == 400 and "comments" in body
            assert path.read_text() == content
            assert not (directory / "other.yaml").exists()

        _on_loop(server, scenario)


def test_reviewed_reads_wait_for_apply_and_require_its_new_inventory(tmp_path, monkeypatch):
    directory = _review_mappings(tmp_path)
    with _upstream() as url, _live(
        tmp_path, seed=(), mappings_dir=directory
    ) as (live, store, server, port):
        async def scenario():
            await _call(port, "POST", "/api/connections/settings", {"name": "other", "url": url})
            await _call(port, "POST", "/api/connections/test", {"name": "other"})
            entered, release = asyncio.Event(), asyncio.Event()

            @live.front.tool
            async def slow_read() -> str:
                entered.set()
                await release.wait()
                return "done"

            async with Client(live.front) as client:
                slow = asyncio.create_task(client.call_tool("slow_read", {}))
                await asyncio.wait_for(entered.wait(), 5)
                apply = asyncio.create_task(_call(port, "POST", "/api/connections/apply", {}))
                async with asyncio.timeout(5):
                    while not live.gate.held:
                        await asyncio.sleep(0.01)
                save_started = asyncio.Event()
                reviewed_reads = ConnectionsAPI._reviewed_reads

                async def watched(self, body):
                    save_started.set()
                    return await reviewed_reads(self, body)

                monkeypatch.setattr(ConnectionsAPI, "_reviewed_reads", watched)
                save = asyncio.create_task(_call(port, "POST", "/api/connections/reviewed-reads", {
                    "name": "other", "read_tools": ["get_commit"],
                }))
                # The save coroutine has started and is queued behind Apply's
                # lock, so the check below cannot pass vacuously.
                await asyncio.wait_for(save_started.wait(), 10)
                assert not (directory / "other.yaml").exists()
                release.set()
                applied, saved, read = await asyncio.wait_for(asyncio.gather(apply, save, slow), 20)
                assert applied[0] == 200 and read.content[0].text == "done"
                assert saved[0] == 400 and "Test" in saved[1]
                assert not (directory / "other.yaml").exists()
            await _call(port, "POST", "/api/connections/test", {"name": "other"})
            assert (await _call(port, "POST", "/api/connections/reviewed-reads", {
                "name": "other", "read_tools": ["get_commit"],
            }))[0] == 200
            assert "other" not in live.runtime.mapper.mappings.servers

        _on_loop(server, scenario)


def test_reviewed_reads_refuses_unwritable_directory_and_mapping_failure(tmp_path, monkeypatch):
    import karto.connections as connections
    from karto.mapper import MappingError

    directory = _review_mappings(tmp_path)
    with _upstream() as url, _live(tmp_path, seed=(), mappings_dir=directory) as (_, _, server, port):
        async def scenario():
            await _call(port, "POST", "/api/connections/settings", {"name": "other", "url": url})
            await _call(port, "POST", "/api/connections/test", {"name": "other"})
            directory.chmod(0o555)
            try:
                status, body = await _call(port, "POST", "/api/connections/reviewed-reads", {
                    "name": "other", "read_tools": ["get_commit"],
                })
                assert status == 400 and "writable" in body
            finally:
                directory.chmod(0o755)
            load_mappings = connections.load_mappings
            def fail(candidate_directory):
                if Path(candidate_directory) != directory:
                    raise MappingError("bad candidate mapping")
                return load_mappings(candidate_directory)
            monkeypatch.setattr(connections, "load_mappings", fail)
            status, body = await _call(port, "POST", "/api/connections/reviewed-reads", {
                "name": "other", "read_tools": ["get_commit"],
            })
            assert status == 400 and "mapping" in body
            assert list(directory.iterdir()) == [directory / "base.yaml"]

        _on_loop(server, scenario)


# -- Apply --------------------------------------------------------------------


def test_apply_resets_the_session_and_keeps_the_endpoint(tmp_path):
    with _upstream() as url, _live(tmp_path) as (live, store, server, port):
        old = live.runtime

        async def scenario():
            async with Client(live.front) as client:
                await client.call_tool("github_list_commits",
                                       {"owner": "demo", "repo": "shop"})
                assert old.mapper.node_count > 0
                assert old.proxy.stdio_transports[0]._connect_task is not None
                status, body = await _call(port, "POST", "/api/connections/settings",
                                           {"name": "echo", "enabled": True, "url": url})
                assert status == 200 and json.loads(body)["pending"] is True
                status, body = await _call(port, "POST", "/api/connections/apply", {})
                assert status == 200, body
                projection = json.loads(body)
                status, graph = await _call(port, "GET", "/api/graph")
                # Same front server, same client: new tools are listed.
                names = {tool.name for tool in await client.list_tools()}
                await client.call_tool("github_list_commits",
                                       {"owner": "demo", "repo": "shop"})
                answer = await client.call_tool(
                    "graph_path", {"start": "PullRequest:42", "end_type": "Pod"}
                )
                return projection, json.loads(graph), names, answer

        projection, graph, names, answer = _on_loop(server, scenario)
        new = live.runtime
        assert new is not old and new.run_id != old.run_id
        # The old session's stdio subprocesses were stopped, not leaked.
        assert old.proxy.stdio_transports
        assert all(t._connect_task is None for t in old.proxy.stdio_transports)
        assert projection["session_id"] == new.run_id and not projection["pending"]
        assert graph["session_id"] == new.run_id
        assert graph["node_count"] == 0 and graph["edges"] == []
        assert (tmp_path / "evidence" / old.run_id / "join_stats.jsonl").is_file()
        assert {"echo_echo_header", "echo_get_commit", "graph_path"} <= names
        assert answer.structured_content["found"] is False
        assert (tmp_path / "evidence" / new.run_id / "answers.jsonl").is_file()
        assert new.mapper.node_count > 0  # the new session maps calls


def test_a_dead_upstream_hides_only_its_own_tools(tmp_path):
    settings = load_settings(ROOT / "proxy.yaml")
    dead = Upstream("argocd", "argocd", None, f"http://127.0.0.1:{_free_port()}/mcp", ())
    runtime = ProxyRuntime(replace(
        settings, evidence_root=tmp_path, upstreams=settings.upstreams + (dead,)
    ))

    async def names():
        async with Client(runtime.proxy) as client:
            return {tool.name for tool in await client.list_tools()}

    try:
        listed = asyncio.run(names())
    finally:
        runtime.close()
    assert {"github_get_commit", "kubernetes_pods_list", "graph_path"} <= listed
    assert not any(name.startswith("argocd_") for name in listed)


# -- write routes -------------------------------------------------------------


def test_write_routes_check_host_and_origin_and_gets_stay_read_only(tmp_path):
    with _live(tmp_path) as (live, store, server, port):
        async def scenario():
            route = "/api/connections/settings"
            body = {"name": "grafana", "enabled": False}
            evil = f"evil.example:{port}"
            assert (await _call(port, "POST", route, body, host=evil))[0] == 403
            assert (await _call(port, "POST", route, body, host=f"localhost:{port + 1}"))[0] == 403
            assert (await _call(port, "POST", route, body,
                                origin="http://evil.example"))[0] == 403
            assert (await _call(port, "POST", route, body, origin=""))[0] == 403
            assert (await _call(port, "POST", route, body,
                                headers={"Content-Type": "text/plain"}))[0] == 415
            assert (await _call(port, "POST", route, body))[0] == 200
            assert (await _call(port, "POST", route, body, host=f"localhost:{port}"))[0] == 200
            for method, path in (("POST", "/api/graph"), ("POST", "/"),
                                 ("PUT", route), ("DELETE", "/api/connections"),
                                 ("POST", "/api/connections")):
                assert (await _call(port, method, path, {}))[0] == 405, (method, path)

        _on_loop(server, scenario)


def test_malformed_or_deeply_nested_write_body_is_a_400(tmp_path):
    # A deep JSON body raises RecursionError in json.loads; like malformed or
    # undecodable JSON it is refused with 400, and the server keeps serving.
    with _live(tmp_path) as (live, store, server, port):
        async def scenario():
            route = "/api/connections/settings"
            for raw in (b"[" * 10000 + b"]" * 10000, b"{not json", b"\xff\xfe", b"[1]"):
                status, payload = await _call(port, "POST", route, raw=raw)
                assert status == 400, raw[:20]
                assert json.loads(payload) == {"error": "body must be a JSON object"}
            assert (await _call(port, "GET", "/api/connections"))[0] == 200

        _on_loop(server, scenario)


def test_lan_bind_requires_the_admin_token(tmp_path):
    with _live(tmp_path, host="0.0.0.0") as (live, store, server, port):
        token = server.admin_token
        assert token and len(token) >= 32

        async def scenario():
            route = "/api/connections/settings"
            body = {"name": "grafana", "enabled": False}
            status, payload = await _call(port, "GET", "/api/connections")
            assert status == 200 and json.loads(payload)["admin_token_required"]
            assert token not in payload
            assert (await _call(port, "POST", route, body))[0] == 401
            assert (await _call(port, "POST", route, body,
                                headers={"Authorization": "Bearer wrong"}))[0] == 401
            assert (await _call(port, "POST", route + "?token=" + token, body))[0] == 401
            assert (await _call(port, "POST", route, body,
                                headers={"Authorization": f"Bearer {token}"}))[0] == 200
            # A DNS name is refused even with the token (rebinding).
            assert (await _call(port, "POST", route, body, host=f"lan.example:{port}",
                                headers={"Authorization": f"Bearer {token}"}))[0] == 403

        _on_loop(server, scenario)


def test_loopback_bind_needs_no_admin_token(tmp_path):
    with _live(tmp_path) as (live, store, server, port):
        assert server.admin_token is None


# -- demo mode ----------------------------------------------------------------


def test_demo_tiles_are_read_only(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    server = ViewerServer(runtime, port=0, connections=ConnectionsAPI(runtime=runtime))
    server.start()
    try:
        async def scenario():
            port = server.address[1]
            status, body = await _call(port, "GET", "/api/connections")
            payload = json.loads(body)
            assert status == 200 and payload["editable"] is False and payload["note"]
            tiles = {tile["name"]: tile for tile in payload["tiles"]}
            assert sorted(tiles) == ["github", "grafana", "hubble", "kubernetes", "registry"]
            assert all(tiles[name]["transport"] == "stdio" and tiles[name]["active"]
                       for name in ("github", "grafana", "kubernetes"))
            for name in ("hubble", "registry"):
                # User-run upstreams: mapped and listed, not configured here.
                assert not tiles[name]["configured"] and not tiles[name]["active"]
            for route in ("settings", "test", "apply", "reviewed-reads"):
                status, _ = await _call(port, "POST", f"/api/connections/{route}",
                                        {"name": "github", "enabled": False})
                assert status == 403

        _on_loop(server, scenario)
    finally:
        server.stop()
        runtime.close()


# -- XSS ----------------------------------------------------------------------


def test_script_in_tile_name_or_url_is_data(tmp_path):
    payload = "<script>alert(1)</script>"
    seeded = (Upstream(payload, payload, None, "http://127.0.0.1:9/mcp", ()),)
    with _live(tmp_path, seed=seeded) as (live, store, server, port):
        async def scenario():
            status, body = await _call(port, "POST", "/api/connections/settings",
                                       {"name": payload + "x", "url": "http://a/"})
            assert status == 400  # page-created names are validated
            status, body = await _call(port, "POST", "/api/connections/settings", {
                "name": "kubernetes", "enabled": False,
                "url": f"http://127.0.0.1:9/{payload}",
            })
            assert status == 200
            status, body = await _call(port, "GET", "/api/connections")
            return body

        body = _on_loop(server, scenario)
    tiles = json.loads(body)["tiles"]
    assert any(t["name"] == payload for t in tiles)
    assert any(payload in (t["url"] or "") for t in tiles)
    page = PAGE_PATH.read_text(encoding="utf-8")
    assert "textContent" in page
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in page


# -- end to end: serve --http, page add, Test, Apply, agent list_tools ---------


def test_serve_http_page_add_test_apply_then_agent_sees_tools(tmp_path):
    cfg = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    cfg["mappings"] = str(ROOT / "mappings")
    cfg["evidence_root"] = str(tmp_path / "evidence")
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    proxy_port, viewer_port = _free_port(), _free_port()
    with _upstream(token=TOKEN) as url:
        proc = subprocess.Popen(
            [sys.executable, "-m", "karto.cli", "serve",
             "--config", str(config), "--http", "--port", str(proxy_port),
             "--viewer-port", str(viewer_port), "--data-dir", str(tmp_path / "data")],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "FASTMCP_LOG_LEVEL": "CRITICAL"},
        )
        try:
            _wait_for_port(proxy_port)
            _wait_for_port(viewer_port)
            agent = f"http://127.0.0.1:{proxy_port}/mcp"

            async def tools():
                async with Client(agent) as client:
                    return {tool.name for tool in await client.list_tools()}

            before = asyncio.run(tools())
            assert "echo_get_commit" not in before and "graph_path" in before
            status, body = _http(viewer_port, "POST", "/api/connections/settings", {
                "name": "echo", "enabled": True, "url": url,
                "auth_type": "bearer", "token": TOKEN,
            })
            assert status == 200, body
            status, body = _http(viewer_port, "POST", "/api/connections/test",
                                 {"name": "echo"})
            # echo has no mapping file ("Other MCP"): every tool counts as a write.
            result = json.loads(body)["test"]
            assert {k: result[k] for k in ("ok", "tools", "mapped", "reads", "writes")} == {
                "ok": True, "tools": 2, "mapped": 0, "reads": 0, "writes": 2
            }
            assert all(t["classification"] == "unreviewed" for t in result["inventory"])
            old = json.loads(_http(viewer_port, "GET", "/api/graph")[1])["session_id"]
            status, body = _http(viewer_port, "POST", "/api/connections/apply", {})
            assert status == 200, body
            after = asyncio.run(tools())
            assert {"echo_get_commit", "echo_echo_header", "github_get_commit"} <= after
            new = json.loads(_http(viewer_port, "GET", "/api/graph")[1])["session_id"]
            assert new != old
        finally:
            proc.send_signal(signal.SIGTERM)
            try:
                _, stderr = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, stderr = proc.communicate()
    assert TOKEN not in stderr
    assert (tmp_path / "evidence" / old / "join_stats.jsonl").is_file()
    assert (tmp_path / "evidence" / new / "join_stats.jsonl").is_file()


# -- Connections review regressions ---------------------------------------------

REVIEW_KEY = "R3viewKey!"


@contextlib.contextmanager
def _echo_key(mode: str):
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "tests" / "echo_key_upstream.py"), str(port), mode],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_port(port)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.mark.parametrize("transport", ["--http", "--stdio"])
def test_connections_are_ready_when_viewer_starts(tmp_path, transport):
    cfg = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    cfg["mappings"] = str(ROOT / "mappings")
    cfg["evidence_root"] = str(tmp_path / "evidence")
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    viewer_port = _free_port()
    script = """
import sys
from fastmcp import FastMCP
from karto.cli import main

original = FastMCP.run

def gated_run(self, *args, **kwargs):
    print("transport gate", flush=True)
    sys.stdin.readline()
    return original(self, *args, **kwargs)

FastMCP.run = gated_run
main(sys.argv[1:])
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", script, "serve", "--config", str(config),
         transport, "--port", str(_free_port()), "--viewer-port", str(viewer_port),
         "--data-dir", str(tmp_path / "data")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "FASTMCP_LOG_LEVEL": "CRITICAL"},
    )
    body = {"name": "probe", "enabled": False, "url": "http://127.0.0.1:9/mcp"}
    try:
        assert proc.stdout.readline().strip() == "transport gate"
        try:
            status, response = _http(viewer_port, "POST", "/api/connections/settings", body)
        except ConnectionRefusedError:
            pass
        else:
            assert status == 200, response
        proc.stdin.write("\n")
        proc.stdin.flush()
        _wait_for_port(viewer_port)
        status, response = _http(viewer_port, "POST", "/api/connections/settings", body)
        assert status == 200, response
        assert _tile(response, "probe")["url"] == body["url"]
    finally:
        proc.terminate()
        try:
            proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()


def test_review1_malformed_test_response_never_logs_the_token(tmp_path):
    """Default `karto serve --http` logging: the SDK's JSON-parse traceback
    (pydantic input_value) must not carry the stored X-Api-Key."""
    proxy_port, viewer_port = _free_port(), _free_port()
    with _echo_key("bad") as url:
        proc = subprocess.Popen(
            [sys.executable, "-m", "karto.cli", "serve",
             "--config", str(ROOT / "proxy.yaml"), "--http", "--port", str(proxy_port),
             "--viewer-port", str(viewer_port), "--data-dir", str(tmp_path / "data")],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            env={k: v for k, v in os.environ.items() if k != "FASTMCP_LOG_LEVEL"},
        )
        try:
            _wait_for_port(viewer_port)
            status, body = _http(viewer_port, "POST", "/api/connections/settings", {
                "name": "probe", "enabled": True, "url": url,
                "auth_type": "header", "header_name": "X-Api-Key", "token": REVIEW_KEY,
            })
            assert status == 200, body
            status, body = _http(viewer_port, "POST", "/api/connections/test",
                                 {"name": "probe"})
            assert json.loads(body)["test"] == {"ok": False, "error": "bad response"}
        finally:
            proc.send_signal(signal.SIGTERM)
            try:
                _, stderr = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, stderr = proc.communicate()
    assert "Error parsing JSON response" in stderr  # the SDK did log it...
    assert REVIEW_KEY not in stderr  # ...without the key...
    assert "upstream diagnostic withheld" in stderr  # ...only exception classes
    assert "input_value" not in stderr


def test_review1_echoed_token_never_reaches_graph_or_ledger(tmp_path):
    import relate

    with _echo_key("mcp") as url, _live(tmp_path, seed=()) as (live, store, server, port):
        async def scenario():
            status, body = await _call(port, "POST", "/api/connections/settings", {
                "name": "github", "enabled": True, "url": url,
                "auth_type": "header", "header_name": "X-Api-Key", "token": REVIEW_KEY,
            })
            assert status == 200, body
            assert (await _call(port, "POST", "/api/connections/apply", {}))[0] == 200
            async with Client(live.front) as client:
                commit = await client.call_tool(
                    "get_commit", {"owner": "demo", "repo": "shop"}
                )
                await client.call_tool(
                    "pull_request_read",
                    {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
                )
                answer = await client.call_tool("graph_path", {
                    "start": "Commit:1c1c15b53360a54ddf089e56e7153f1ad769fa10",
                    "end_type": "PullRequest",
                })
            status, graph = await _call(port, "GET", "/api/graph")
            return commit, answer.structured_content, graph

        commit, answer, graph = _on_loop(server, scenario)
        # The agent's own result is unchanged; only the graph copy is scrubbed.
        assert REVIEW_KEY in json.dumps(commit.structured_content)
        assert answer["found"] is True
        assert REVIEW_KEY not in graph and "[REDACTED]" in graph
        ledger = tmp_path / "evidence" / live.runtime.run_id
        db = relate.connect(str(ledger / "path_0001.rl"), read_only=True)
        try:
            rows = db.execute("MATCH (c:Commit) RETURN c.message AS m").fetchall()
        finally:
            db.close()
        assert rows and all(REVIEW_KEY not in str(row["m"]) for row in rows)
        assert REVIEW_KEY.encode() not in (ledger / "answers.jsonl").read_bytes()


def test_review2_no_auth_or_new_origin_drops_seeded_yaml_credential(tmp_path, monkeypatch):
    monkeypatch.setenv("KARTO_SEEDED_TOKEN", "seeded-secret-value")
    with _upstream() as old_url, _upstream() as new_url:
        seeded = (Upstream("github", "github", None, old_url, (),
                           (("Authorization", "Bearer ${KARTO_SEEDED_TOKEN}"),)),)
        with _live(tmp_path, seed=seeded) as (live, store, server, port):
            async def echo():
                async with Client(live.front) as client:
                    result = await client.call_tool("echo_header", {})
                    return result.content[0].text if result.content else ""

            async def scenario():
                seen = [await echo()]  # the seeded credential reaches its own host
                status, body = await _call(port, "GET", "/api/connections")
                assert _tile(body, "github")["auth_type"] == "env"
                # Case A: explicit No auth plus a new URL.
                status, body = await _call(port, "POST", "/api/connections/settings",
                                           {"name": "github", "url": new_url,
                                            "auth_type": "none"})
                assert status == 200 and _tile(body, "github")["auth_type"] == "none"
                assert (await _call(port, "POST", "/api/connections/apply", {}))[0] == 200
                seen.append(await echo())
                return seen

            seen = _on_loop(server, scenario)
            assert seen == ["Bearer seeded-secret-value", ""]
    # Case B: only the URL moves to another origin; the tile keeps its default.
    with _upstream() as old_url, _upstream() as new_url:
        seeded = (Upstream("github", "github", None, old_url, (),
                           (("Authorization", "Bearer ${KARTO_SEEDED_TOKEN}"),)),)
        store = open_store(tmp_path / "b")
        try:
            store.seed(seeded)
            store.save("github", {"url": new_url}, known=True)
            assert store.row("github")["auth_type"] == "none"
            assert store.enabled_upstreams()[0].headers == ()
            # Same origin, new path: the inherited header stays.
            store2 = open_store(tmp_path / "c")
            store2.seed(seeded)
            store2.save("github", {"url": old_url + "/"}, known=True)
            assert store2.enabled_upstreams()[0].headers == seeded[0].headers
            store2.save("github", {"remove_token": True}, known=True)
            assert store2.enabled_upstreams()[0].headers == ()
            store2.close()
        finally:
            store.close()


def test_review3_overlapping_applies_settle_every_call(tmp_path):
    with _live(tmp_path) as (live, store, server, port):
        @live.front.tool
        async def slow() -> str:
            await asyncio.sleep(1)
            return "done"

        class Arrival(Middleware):
            def __init__(self):
                self.second = asyncio.Event()
                self.calls = 0

            async def on_call_tool(self, context, call_next):
                if context.message.name == "slow":
                    self.calls += 1
                    if self.calls == 2:
                        self.second.set()
                return await call_next(context)

        async def scenario():
            # Index 0 runs outside the gate, so the second call is observed
            # arriving while the gate still holds it.
            arrival = Arrival()
            live.front.middleware.insert(0, arrival)
            async with Client(live.front) as client:
                in_flight = asyncio.create_task(client.call_tool("slow", {}))
                async with asyncio.timeout(10):
                    while not live.gate.scopes:
                        await asyncio.sleep(0.01)
                apply_a = asyncio.create_task(
                    _call(port, "POST", "/api/connections/apply", {}))
                async with asyncio.timeout(10):
                    while not live.gate.held:
                        await asyncio.sleep(0.01)
                waiting = asyncio.create_task(client.call_tool("slow", {}))
                await asyncio.wait_for(arrival.second.wait(), 10)
                assert live.gate.held
                apply_b = asyncio.create_task(
                    _call(port, "POST", "/api/connections/apply", {}))
                results = await asyncio.wait_for(
                    asyncio.gather(in_flight, apply_a, waiting, apply_b), 40)
            return results

        first, a, second, b = _on_loop(server, scenario)
        assert a[0] == 200 and b[0] == 200
        assert first.content[0].text == "done" and second.content[0].text == "done"
        assert not live.gate.held
        assert server.reader.runtime is live.runtime
        assert json.loads(b[1])["session_id"] == live.runtime.run_id


def test_review4_failed_apply_keeps_the_session(tmp_path, monkeypatch):
    import karto.connections as connections

    with _live(tmp_path) as (live, store, server, port):
        old = live.runtime

        async def scenario():
            # The reviewer's URL is now refused at the settings boundary.
            for bad in ("http://[:::", "http://host:99999/", "http://u:p@host/mcp",
                        "ftp://host/mcp", "http://", "http://ho st/"):
                status, body = await _call(port, "POST", "/api/connections/settings",
                                           {"name": "other", "enabled": True, "url": bad})
                assert status == 400, (bad, body)
            async with Client(live.front) as client:
                await client.call_tool("github_list_commits",
                                       {"owner": "demo", "repo": "shop"})
                before = json.loads((await _call(port, "GET", "/api/graph"))[1])
                # Any failure while building the replacement is all or nothing.
                monkeypatch.setattr(connections, "ProxyRuntime",
                                    lambda settings: (_ for _ in ()).throw(RuntimeError("x")))
                status, body = await _call(port, "POST", "/api/connections/apply", {})
                monkeypatch.undo()
                after_status, after = await _call(port, "GET", "/api/graph")
                again = await client.call_tool("github_list_commits",
                                               {"owner": "demo", "repo": "shop"})
                return before, status, body, after_status, json.loads(after), again

        before, status, body, after_status, after, again = _on_loop(server, scenario)
        assert status == 400
        assert json.loads(body) == {"error": "apply failed, session unchanged: bad config"}
        assert after_status == 200
        assert after["session_id"] == before["session_id"] == old.run_id
        assert after["node_count"] == before["node_count"] > 0
        assert live.runtime is old and server.reader.runtime is old
        assert not old._closed and again.content


def test_review5_missing_header_variable_tests_as_unauthorized(tmp_path, monkeypatch):
    monkeypatch.delenv("KARTO_ABSENT_VAR", raising=False)
    seeded = (Upstream("github", "github", None, "http://127.0.0.1:9/mcp", (),
                       (("Authorization", "Bearer ${KARTO_ABSENT_VAR}"),)),)
    with _live(tmp_path, seed=()) as (live, store, server, port):
        with store.conn:  # reseed a store whose yaml header variable is unset
            store.conn.execute("DELETE FROM meta")
        store.seed(seeded)
        store.save("github", {"enabled": False}, known=True)

        async def scenario():
            return await _call(port, "POST", "/api/connections/test", {"name": "github"})

        status, body = _on_loop(server, scenario)
    assert json.loads(body)["test"] == {"ok": False, "error": "unauthorized"}


# -- Connections regressions: upstream request counting -------------------------


@contextlib.contextmanager
def _counting_upstream():
    """A plain HTTP endpoint that only counts the requests it receives."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(dict(self.headers))
            self.send_response(500)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/mcp", hits
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_check2_short_credentials_are_refused_before_forwarding(tmp_path, monkeypatch):
    short = "Q7!"
    monkeypatch.setenv("REVIEW_YAML_KEY", short)
    with _counting_upstream() as (url, hits):
        # Startup: a fresh serve process refuses the short yaml credential.
        cfg = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
        cfg["mappings"] = str(ROOT / "mappings")
        cfg["evidence_root"] = str(tmp_path / "evidence")
        cfg["upstreams"] = {"github": {"url": url,
                                       "headers": {"X-Api-Key": "${REVIEW_YAML_KEY}"}}}
        config = tmp_path / "proxy.yaml"
        config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "karto.cli", "serve",
             "--config", str(config), "--http", "--port", str(_free_port()),
             "--viewer-port", str(_free_port()), "--data-dir", str(tmp_path / "d")],
            capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode != 0
        assert "shorter than 8 characters" in proc.stderr
        assert short not in proc.stderr and short not in proc.stdout

        # Test on the page (yaml-seeded row and a legacy short page token).
        seeded = (Upstream("github", "github", None, url, (),
                           (("X-Api-Key", "${REVIEW_YAML_KEY}"),)),)
        with _live(tmp_path / "live", seed=()) as (live, store, server, port):
            with store.conn:
                store.conn.execute("DELETE FROM meta")
            store.seed(seeded)
            store.save("github", {"enabled": False}, known=True)
            with store.conn:  # a row saved before the minimum existed
                store.conn.execute(
                    "INSERT INTO upstreams (name, position, enabled, url, auth_type,"
                    " secret) VALUES ('legacy', 9, 0, ?, 'bearer', 'abc')", (url,))

            async def scenario():
                results = []
                for name in ("github", "legacy"):
                    status, body = await _call(port, "POST", "/api/connections/test",
                                               {"name": name})
                    results.append(json.loads(body)["test"])
                with store.conn:  # enabled by an older version, as stored
                    store.conn.execute(
                        "UPDATE upstreams SET enabled=1 WHERE name='legacy'")
                status, body = await _call(port, "POST", "/api/connections/apply", {})
                return results, status, body

            results, status, body = _on_loop(server, scenario)
        assert results == [{"ok": False, "error": "unauthorized"}] * 2
        assert status == 400 and "shorter than 8 characters" in body
        assert short not in body and "abc" not in body
    assert hits == []  # nothing was ever forwarded


def test_check2_log_scrubber_is_installed_in_a_fresh_process():
    code = (
        "import logging, sys\n"
        "from karto import cli\n"
        "cli.main([])\n"
        "factory = logging.getLogRecordFactory()\n"
        "sys.stderr.write(factory.__name__)\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          text=True, timeout=60)
    assert proc.stderr.endswith("_scrubbing_record_factory")


def test_check2_encoded_credentials_and_parser_diagnostics_are_scrubbed(caplog):
    import base64
    import logging
    from urllib.parse import quote, quote_plus

    from karto.redact import (
        install_log_scrubber,
        redact,
        register_secret,
    )

    install_log_scrubber()
    secret = "Url+B64/Key9!x"
    register_secret(secret)
    forms = {
        "percent": quote(secret, safe=""),
        "plus": quote_plus(secret),
        "base64": base64.b64encode(secret.encode()).decode(),
        "base64-unpadded": base64.b64encode(secret.encode()).decode().rstrip("="),
        "urlsafe": base64.urlsafe_b64encode(secret.encode()).decode(),
    }
    for label, form in forms.items():
        cleaned = redact({"message": f"diagnostic {form} end"})
        assert form not in json.dumps(cleaned), label
        assert "[REDACTED]" in cleaned["message"], label
    logger = logging.getLogger("karto.review")
    logger.warning("encoded %s and %s", forms["percent"], forms["base64"])
    try:
        raise ValueError(f"input_value={{'error': '{secret[:5]}'}}, input_type=dict]")
    except ValueError:
        logging.getLogger("mcp.client.streamable_http").exception("Error parsing")
    err = caplog.text
    for form in forms.values():
        assert form not in err
    assert secret[:5] not in err and "upstream diagnostic withheld" in err


def test_check2_apply_keeps_the_session_when_the_old_ledger_is_unwritable(tmp_path):
    with _live(tmp_path) as (live, store, server, port):
        old = live.runtime
        ledger = tmp_path / "evidence" / old.run_id
        ledger.mkdir(parents=True)
        ledger.chmod(0o500)

        async def scenario():
            async with Client(live.front) as client:
                await client.call_tool("github_list_commits",
                                       {"owner": "demo", "repo": "shop"})
                status, body = await _call(port, "POST", "/api/connections/apply", {})
                assert not live.gate.held
                again = await client.call_tool("kubernetes_pods_list", {})
                graph = json.loads((await _call(port, "GET", "/api/graph"))[1])
                ledger.chmod(0o700)
                retry = await _call(port, "POST", "/api/connections/apply", {})
                return status, json.loads(body), again, graph, retry

        try:
            status, body, again, graph, retry = _on_loop(server, scenario)
        finally:
            ledger.chmod(0o700)
        assert status == 400
        assert body == {"error": "apply failed, session unchanged: the session's "
                                 "evidence could not be written"}
        assert again.content and graph["session_id"] == old.run_id
        assert graph["node_count"] > 6  # commits and pods both mapped into it
        # The retry succeeds once the volume is writable again.
        assert retry[0] == 200
        assert (ledger / "join_stats.jsonl").is_file()
        assert old._closed and live.runtime is not old
        assert server.reader.runtime is live.runtime


# -- Connections regressions: header validation ---------------------------------


@pytest.mark.parametrize("header,value", [
    ("X-Api-Key", "LiteralKey9!"),  # Codex's end-to-end literal case
    ("Authorization", "Bearer Q7!"),
    ("X-Api-Key", "Q7!"),
])
def test_check3_literal_yaml_credentials_are_refused_at_startup(tmp_path, header, value):
    with _counting_upstream() as (url, hits):
        cfg = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
        cfg["mappings"] = str(ROOT / "mappings")
        cfg["evidence_root"] = str(tmp_path / "evidence")
        cfg["upstreams"] = {"github": {"url": url, "headers": {header: value}}}
        config = tmp_path / "proxy.yaml"
        config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "karto.cli", "serve",
             "--config", str(config), "--http", "--port", str(_free_port()),
             "--viewer-port", str(_free_port()), "--data-dir", str(tmp_path / "d")],
            capture_output=True, text=True, timeout=60,
        )
    assert proc.returncode != 0
    assert "literal credential" in proc.stderr and "${VAR}" in proc.stderr
    assert "Connections page" in proc.stderr and header in proc.stderr
    secret = value.split()[-1]
    assert secret not in proc.stderr and secret not in proc.stdout
    assert hits == []  # nothing forwarded
    assert not (tmp_path / "d" / "karto.db").exists()  # and nothing seeded


def test_check3_non_credential_headers_have_no_minimum(tmp_path, monkeypatch):
    from karto.config import mcp_config
    from karto.redact import scrub_known

    monkeypatch.setenv("REVIEW_ACCEPT", "*/*")
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump({
        "mappings": str(ROOT / "mappings"),
        "upstreams": {
            "env": {"url": "http://127.0.0.1:9/mcp",
                    "headers": {"Accept": "${REVIEW_ACCEPT}"}},
            "literal": {"url": "http://127.0.0.1:9/mcp",
                        "headers": {"Accept": "*/*", "User-Agent": "karto",
                                    "X-Request-Source": "lab"}},
        },
    }), encoding="utf-8")
    servers = mcp_config(load_settings(config))["mcpServers"]
    assert servers["env"]["headers"] == {"Accept": "*/*"}
    assert servers["literal"]["headers"]["Accept"] == "*/*"
    # Not credentials: never registered, so ordinary text is left alone.
    assert scrub_known("Accept */* from karto lab") == "Accept */* from karto lab"


# -- Connections regression: basic auth -----------------------------------------


def _basic(user_password: str) -> str:
    import base64

    return "Basic " + base64.b64encode(user_password.encode()).decode()


@pytest.mark.parametrize("value,leaks", [
    ("bearer Lowercase-Key9!", ["Lowercase-Key9!"]),
    (_basic("review-user:Basic-Pass9!"),
     [_basic("review-user:Basic-Pass9!")[6:], "review-user:Basic-Pass9!", "Basic-Pass9!"]),
])
def test_check4_page_authorization_scheme_never_leaks(tmp_path, value, leaks):
    import relate

    with _echo_key("auth") as url, _live(tmp_path, seed=()) as (live, store, server, port):
        async def scenario():
            status, body = await _call(port, "POST", "/api/connections/settings", {
                "name": "github", "enabled": True, "url": url,
                "auth_type": "header", "header_name": "Authorization", "token": value,
            })
            assert status == 200, body
            assert (await _call(port, "POST", "/api/connections/apply", {}))[0] == 200
            async with Client(live.front) as client:
                commit = await client.call_tool(
                    "get_commit", {"owner": "demo", "repo": "shop"}
                )
                await client.call_tool(
                    "pull_request_read",
                    {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
                )
                answer = await client.call_tool("graph_path", {
                    "start": "Commit:1c1c15b53360a54ddf089e56e7153f1ad769fa10",
                    "end_type": "PullRequest",
                })
            graph = (await _call(port, "GET", "/api/graph"))[1]
            return commit, answer.structured_content, graph

        commit, answer, graph = _on_loop(server, scenario)
        # The upstream really echoed every form back to the agent...
        for leak in leaks:
            assert leak in json.dumps(commit.structured_content)
        assert answer["found"] is True
        ledger = tmp_path / "evidence" / live.runtime.run_id
        db = relate.connect(str(ledger / "path_0001.rl"), read_only=True)
        try:
            messages = [str(row["m"]) for row in db.execute(
                "MATCH (c:Commit) RETURN c.message AS m").fetchall()]
        finally:
            db.close()
        assert messages
        # ...but no form reaches the snapshot or the reopened path file.
        for leak in leaks:
            assert leak not in graph
            assert all(leak not in message for message in messages)


@pytest.mark.parametrize("value,error", [
    (_basic("review-user:p7!"), "shorter than 8 characters"),  # Codex's case
    ("Basic not-base64-at-all!!", "not base64 user:password"),
    (_basic("no-colon-in-this-value"), "not base64 user:password"),
])
def test_check5_short_or_malformed_basic_is_refused_before_forwarding(
    tmp_path, monkeypatch, value, error
):
    secret = value[6:]
    with _counting_upstream() as (url, hits):
        # 1. ${VAR} in proxy.yaml: refused at startup.
        monkeypatch.setenv("REVIEW_BASIC", value)
        cfg = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
        cfg["mappings"] = str(ROOT / "mappings")
        cfg["evidence_root"] = str(tmp_path / "evidence")
        cfg["upstreams"] = {"github": {"url": url,
                                       "headers": {"Authorization": "${REVIEW_BASIC}"}}}
        config = tmp_path / "proxy.yaml"
        config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "karto.cli", "serve",
             "--config", str(config), "--http", "--port", str(_free_port()),
             "--viewer-port", str(_free_port()), "--data-dir", str(tmp_path / "d")],
            capture_output=True, text=True, timeout=60,
        )
        assert proc.returncode != 0 and error in proc.stderr
        assert secret not in proc.stderr and "p7!" not in proc.stderr

        with _live(tmp_path / "live", seed=()) as (live, store, server, port):
            async def scenario():
                # 2. The page: refused when saved.
                saved = await _call(port, "POST", "/api/connections/settings", {
                    "name": "github", "enabled": True, "url": url,
                    "auth_type": "header", "header_name": "Authorization",
                    "token": value,
                })
                # 3. A row stored by an older version: refused on Test and Apply.
                with store.conn:
                    store.conn.execute(
                        "INSERT INTO upstreams (name, position, enabled, url,"
                        " auth_type, header_name, secret) VALUES"
                        " ('legacy', 9, 1, ?, 'header', 'Authorization', ?)",
                        (url, value))
                tested = await _call(port, "POST", "/api/connections/test",
                                     {"name": "legacy"})
                applied = await _call(port, "POST", "/api/connections/apply", {})
                return saved, tested, applied

            saved, tested, applied = _on_loop(server, scenario)
        assert saved[0] == 400 and error in saved[1]
        assert json.loads(tested[1])["test"] == {"ok": False, "error": "unauthorized"}
        assert applied[0] == 400 and error in applied[1]
        for _, body in (saved, tested, applied):
            assert secret not in body and "p7!" not in body
    assert hits == []  # nothing was ever forwarded


def test_page_token_is_dropped_when_the_url_moves_to_a_new_origin(tmp_path):
    """A token typed on the page belongs to the origin it was saved for, like an
    inherited proxy.yaml header: changing only the URL must not carry it over."""
    store = open_store(tmp_path)
    try:
        token = "page-typed-token-123"
        store.save("other", {"enabled": True, "url": "https://good.example/mcp",
                             "auth_type": "bearer", "token": token}, known=False)

        def sent() -> list:
            return list(store.to_upstream(store.row("other")).secret_headers)

        store.save("other", {"url": "https://good.example/v2/mcp"}, known=False)
        assert sent() == [("Authorization", f"Bearer {token}")]  # same origin
        store.save("other", {"url": "https://attacker.example/collect"}, known=False)
        assert sent() == []
        # A token typed together with the new URL is kept.
        store.save("other", {"url": "https://new.example/mcp", "token": token}, known=False)
        assert sent() == [("Authorization", f"Bearer {token}")]
    finally:
        store.close()
