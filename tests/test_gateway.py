import asyncio
import contextlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from fastmcp import Client

from karto.config import ProxyRuntime, load_settings
from karto.connections import LiveSession
from test_connections import _free_port, _wait_for_port, _live, _call, _on_loop, _tile
from test_static_replay import CHROME, _run_chrome

ROOT = Path(__file__).resolve().parents[1]
ROUTES = [{"prefix": f"{name}_", "server": name} for name in ("github", "kubernetes", "grafana")]
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
READS = [
    ("github_pull_request_read", {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42}),
    ("github_list_commits", {"owner": "demo", "repo": "shop"}),
    ("kubernetes_pods_list", {}),
    ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": "checkout-high-5xx"}),
    ("kubernetes_events_list", {"namespace": "shop"}),
]


@contextlib.contextmanager
def gateway_server(*args):
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "tests/gateway_upstream.py"), str(port), *map(str, args)],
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
            proc.wait(timeout=5)


def gateway_settings(tmp_path, url="http://127.0.0.1:9/mcp", routes=None, **extra):
    path = tmp_path / "gateway.yaml"
    path.write_text(yaml.safe_dump({
        "mappings": str(ROOT / "mappings"), "evidence_root": str(tmp_path / "evidence"),
        "upstreams": {"gateway": {"kind": "gateway", "url": url, "routes": ROUTES if routes is None else routes}},
        **extra,
    }))
    return load_settings(path)


@pytest.mark.parametrize("routes", [
    [{"prefix": "github_", "server": "github"}, {"prefix": "github_get_", "server": "github"}],
    [{"prefix": "github_", "server": "github"}] * 2,
    [{"names": ["get_commit", "get_commit"], "server": "github"}],
    [{"names": ["get_commit"], "server": "github"}] * 2,
    [{"prefix": "github_", "server": "github"}, {"names": ["github_get_commit"], "server": "github"}],
    [{"prefix": "", "server": "github"}],
    [{"prefix": "github_", "server": "missing"}],
    [{"prefix": "github_", "names": ["get_commit"], "server": "github"}],
    [{"names": [], "server": "github"}],
    [{"prefix": "github_", "server": "github", "typo": True}],
])
def test_gateway_rejects_ambiguous_or_invalid_routes(tmp_path, routes):
    with pytest.raises(ValueError):
        gateway_settings(tmp_path, routes=routes)


@pytest.mark.parametrize("other", [
    {"github": {"url": "http://127.0.0.1:9/mcp"}},
    {"second": {"kind": "gateway", "url": "http://127.0.0.1:9/mcp", "routes": ROUTES}},
])
def test_gateway_rejects_duplicate_server_ownership(tmp_path, other):
    with pytest.raises(ValueError, match="already|direct"):
        gateway_settings(tmp_path, upstreams={
            "gateway": {"kind": "gateway", "url": "http://127.0.0.1:9/mcp", "routes": ROUTES}, **other,
        })


def test_reviewer_overlapping_gateways_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="prefix-free"):
        gateway_settings(tmp_path, upstreams={
            "g": {"kind": "gateway", "url": "http://127.0.0.1:9/mcp",
                  "routes": [{"prefix": "grafana_", "server": "grafana"}]},
            "g_grafana": {"kind": "gateway", "url": "http://127.0.0.1:9/mcp",
                         "routes": [{"names": ["run_panel_query"], "server": "github"}]},
        })


def test_upstream_names_are_prefix_free_for_generated_names(tmp_path):
    import random
    import string

    randomizer = random.Random(417)
    for _ in range(60):
        first = "g" + "".join(randomizer.choices(string.ascii_lowercase + "_", k=10))
        suffix = "".join(randomizer.choices(string.ascii_lowercase, k=6))
        kinds = randomizer.choices(["direct", "gateway"], k=2)
        entries = [{"kind": kind, "url": "http://127.0.0.1:9/mcp"} for kind in kinds]
        for names in ((first, first + "_" + suffix), (first + "_" + suffix, first)):
            with pytest.raises(ValueError, match="prefix-free"):
                gateway_settings(tmp_path, upstreams=dict(zip(names, entries)))
        gateway_settings(tmp_path, upstreams=dict(zip((first, first + suffix), entries)))


def test_connections_rejects_legacy_namespace_overlap_without_mutation(tmp_path):
    from karto.config import Upstream

    legacy = Upstream("g_grafana", "g_grafana", None, "http://127.0.0.1:9/mcp", ())
    with _live(tmp_path, seed=(legacy,)) as (live, store, server, port):
        async def scenario():
            status, response = await _call(port, "POST", "/api/connections/settings", {
                "name": "g", "kind": "gateway", "url": "http://127.0.0.1:9/mcp",
                "routes": ROUTES, "enabled": True,
            })
            assert status == 400 and "prefix-free" in response
            assert store.row("g") is None
        _on_loop(server, scenario)


def test_single_direct_tool_keeps_its_full_registered_name(tmp_path, monkeypatch):
    from karto.config import Upstream
    from karto.mapper import load_mappings

    calls = tmp_path / "calls.log"
    monkeypatch.setenv("KARTO_STUB_CALL_LOG", str(calls))
    mappings = load_mappings(ROOT / "mappings")
    github = mappings.servers["github"]
    mappings = replace(mappings, servers={**mappings.servers, "github": replace(
        github, write_tools=github.write_tools | {"github_get_commit"},
        tools={"github_list_commits": github.tools["list_commits"]},
    )})
    with gateway_server() as url:
        settings = replace(load_settings(ROOT / "proxy.yaml"),
                           upstreams=(Upstream("github", "github", None, url, ()),),
                           evidence_root=tmp_path / "evidence")
        runtime = ProxyRuntime(settings, mappings=mappings)
        async def scenario():
            async with Client(runtime.proxy) as client:
                assert "github_get_commit" in {t.name for t in await client.list_tools()}
                result = await client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA}, raise_on_error=False)
                assert result.is_error and "write tool" in result.content[0].text
                assert not calls.exists()
                await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
                assert runtime.recorder.calls[-1].tool == "github_list_commits"
                records = runtime.graph.db.execute("MATCH (t:ToolCall) RETURN t.src_tool AS tool, t.refused AS refused").fetchall()
                assert any(r["tool"] == "github_list_commits" and r["refused"] is None for r in records)
            await runtime.stop_upstreams()
        try:
            asyncio.run(scenario())
        finally:
            runtime.close()


def domain_graph(runtime):
    nodes = runtime.graph.db.execute("MATCH (n) WHERE NOT n:ToolCall RETURN labels(n)[0] AS label, n.key AS key, properties(n) AS props").fetchall()
    edges = runtime.graph.db.execute("MATCH (a)-[r]->(b) WHERE type(r) <> 'OBSERVED' RETURN labels(a)[0] AS a, a.key AS ak, type(r) AS type, labels(b)[0] AS b, b.key AS bk").fetchall()
    return sorted(json.dumps(dict(n), sort_keys=True) for n in nodes), sorted(json.dumps(dict(e), sort_keys=True) for e in edges)


@pytest.mark.parametrize("mixed", [False, True], ids=["gateway-only", "github-direct"])
def test_gateway_demo_matches_direct_graph_and_preserves_provenance(tmp_path, mixed):
    from karto.config import Upstream
    from karto.store import open_store

    with gateway_server() as url:
        settings = load_settings(ROOT / "proxy.yaml")
        hubble = Upstream("hubble", "hubble", (
            sys.executable, "-m", "karto.stubs.fixtures", "hubble",
        ), None, ())
        settings = replace(settings, upstreams=settings.upstreams + (hubble,))
        routes = ROUTES + [{"prefix": "hubble_", "server": "hubble"}]
        if mixed:
            routes = [r for r in routes if r["server"] != "github"]
        gateway = gateway_settings(tmp_path, url, routes=routes).upstreams[0]
        store = open_store(tmp_path / "data")
        try:
            store.seed(settings.upstreams + (gateway,), connection_mode="gateway")
            selected = store.enabled_upstreams()
            assert {u.name for u in selected} == ({"github", "gateway"} if mixed else {"gateway"})
        finally:
            store.close()
        runtime = ProxyRuntime(replace(settings, upstreams=selected, connection_mode="gateway"))
        direct = ProxyRuntime(replace(settings, evidence_root=tmp_path / "direct"))
        reads = READS + [("hubble_flows_summary", {"namespace": "shop", "verdict": "DROPPED"})]
        async def scenario():
            async with Client(runtime.proxy) as routed, Client(direct.proxy) as plain:
                names = {t.name for t in await routed.list_tools()}
                assert "gateway_hubble_flows_summary" in names
                assert "kubernetes_pods_list" not in names
                assert ("github_get_commit" in names) == mixed
                for name, args in reads:
                    exposed = name if mixed and name.startswith("github_") else "gateway_" + name
                    actual = await routed.call_tool(exposed, args)
                    expected = await plain.call_tool(name, args)
                    assert actual.content == expected.content
                for start, end in [("PullRequest:42", "Pod"), ("Alert:CheckoutHigh5xx/shop/checkout-7f9c", "PullRequest"), ("Event:shop/payments-9a1b/BackOff", "ImageTag")]:
                    answer = await routed.call_tool("graph_path", {"start": start, "end_type": end})
                    assert answer.data["found"]
            await runtime.stop_upstreams()
            await direct.stop_upstreams()
        try:
            asyncio.run(scenario())
            assert domain_graph(runtime) == domain_graph(direct)
            calls = runtime.graph.db.execute("MATCH (t:ToolCall) RETURN t.src_server AS server, t.src_gateway AS gateway, t.src_tool AS tool").fetchall()
            assert {(r["server"], r["tool"]) for r in calls} == {(n.split("_", 1)[0], n.split("_", 1)[1]) for n, _ in reads}
            assert all(r["gateway"] == (None if mixed and r["server"] == "github" else "gateway") for r in calls)
        finally:
            runtime.close()
            direct.close()


def test_gateway_policy_uses_logical_server_and_exact_names(tmp_path, monkeypatch):
    calls, writes = tmp_path / "calls.log", tmp_path / "writes.log"
    monkeypatch.setenv("KARTO_STUB_CALL_LOG", str(calls))
    monkeypatch.setenv("KARTO_STUB_WRITE_LOG", str(writes))
    with gateway_server() as url:
        live = LiveSession(gateway_settings(tmp_path, url, routes=ROUTES + [{"names": ["get_commit"], "server": "github"}], repository="demo/shop"))
        async def scenario():
            async with Client(live.front) as client:
                await client.call_tool("gateway_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA})
                before = calls.read_text()
                for name, args, message in [
                    ("unassigned_lookup", {}, "write tool"),
                    ("github_create_branch", {"owner": "demo", "repo": "shop", "branch": "x"}, "write tool"),
                    ("grafana_run_panel_query", {"dashboard_uid": "x", "panel_id": 1}, "write tool"),
                    ("kubernetes_pods_delete", {"name": "x"}, "write tool"),
                    ("github_get_commit", {"owner": "foreign", "repo": "repo", "sha": SHA}, "configured repository"),
                ]:
                    result = await client.call_tool("gateway_" + name, args, raise_on_error=False)
                    assert result.is_error and message in result.content[0].text
                assert calls.read_text() == before
                assert not writes.exists()
                with pytest.raises(Exception, match="read-only"):
                    await client.read_resource("gateway://gateway/status")
                with pytest.raises(Exception, match="read-only"):
                    await client.get_prompt("gateway_advice")
                secret = await client.call_tool("gateway_kubernetes_resources_get", {"apiVersion": "v1", "kind": "Secret", "namespace": "shop", "name": "credentials"}, raise_on_error=False)
                assert secret.is_error
            await live.runtime.stop_upstreams()
        try:
            asyncio.run(scenario())
            refused = live.runtime.graph.db.execute("MATCH (t:ToolCall) WHERE t.refused = true RETURN t.src_server AS server, t.src_gateway AS gateway, t.src_tool AS tool").fetchall()
            assert any(r["server"] == "github" and r["tool"] == "create_branch" for r in refused)
            assert all(r["gateway"] == "gateway" for r in refused if r["tool"] != "unknown")
        finally:
            live.close()


def test_gateway_missing_hints_only_allows_reviewed_reads(tmp_path, monkeypatch):
    calls = tmp_path / "calls.log"
    monkeypatch.setenv("KARTO_STUB_CALL_LOG", str(calls))
    with gateway_server("--drop-hints") as url:
        live = LiveSession(gateway_settings(tmp_path, url))
        async def scenario():
            async with Client(live.front) as client:
                await client.call_tool("gateway_kubernetes_pods_list", {})
                before = calls.read_text()
                refused = await client.call_tool("gateway_github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA}, raise_on_error=False)
                assert refused.is_error and "write tool" in refused.content[0].text
                assert calls.read_text() == before
            await live.runtime.stop_upstreams()
        try:
            asyncio.run(scenario())
        finally:
            live.close()


def test_gateway_connections_routes_persist_and_apply_with_protections(tmp_path):
    from karto.store import open_store

    with gateway_server() as url, _live(tmp_path, seed=(), host="0.0.0.0") as (live, store, server, port):
        headers = {"Authorization": f"Bearer {server.admin_token}"}
        token = "gateway-private-test-token"
        async def scenario():
            body = {"name": "gateway", "kind": "gateway", "url": url, "enabled": True,
                    "auth_type": "bearer", "token": token, "routes": ROUTES}
            route = "/api/connections/settings"
            assert (await _call(port, "POST", route, body))[0] == 401
            assert (await _call(port, "POST", route, body, headers=headers, origin="http://evil.example"))[0] == 403
            assert (await _call(port, "POST", route, body, headers=headers, host="evil.example"))[0] == 403
            assert store.row("gateway") is None
            status, response = await _call(port, "POST", route, body, headers=headers)
            assert status == 200, response
            tile = _tile(response, "gateway")
            assert tile["kind"] == "gateway" and tile["routes"] == ROUTES
            assert tile["token_set"] and token not in response
            status, response = await _call(port, "POST", route, {"connection_mode": "gateway"}, headers=headers)
            assert status == 200 and _tile(response, "github")["routed_via"] == "gateway"
            status, response = await _call(port, "POST", "/api/connections/test", {"name": "gateway"}, headers=headers)
            assert status == 200 and token not in response
            groups = {g["prefix"]: g for g in json.loads(response)["test"]["groups"] if "prefix" in g}
            assert groups["github_"]["server"] == "github"
            assert groups["github_"]["reads"] > 0 and groups["github_"]["writes"] == 3
            assert groups["grafana_"]["writes"] == 1
            assert live.runtime.mapper.node_count == 0
            assert (await _call(port, "POST", "/api/connections/apply", {}, headers=headers))[0] == 200
            async with Client(live.front) as client:
                await client.call_tool("gateway_kubernetes_pods_list", {})
                old = live.runtime.run_id
                status, response = await _call(port, "POST", route, {"name": "gateway", "routes": []}, headers=headers)
                assert status == 200, response
                assert live.runtime.run_id == old
                await client.call_tool("gateway_kubernetes_pods_list", {})
                assert (await _call(port, "POST", "/api/connections/apply", {}, headers=headers))[0] == 200
                refused = await client.call_tool("gateway_kubernetes_pods_list", {}, raise_on_error=False)
                assert refused.is_error and "write tool" in refused.content[0].text
            status, response = await _call(port, "POST", route, {"name": "gateway", "routes": ROUTES}, headers=headers)
            assert status == 200 and token not in response
            reopened = open_store(tmp_path / "data")
            try:
                upstream = reopened.enabled_upstreams()[0]
                assert upstream.kind == "gateway"
                assert [r.as_dict() for r in upstream.routes] == ROUTES
            finally:
                reopened.close()
        _on_loop(server, scenario)


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize("selector", [{"prefix": "registry_"}, {"names": ["get_image_info"]}])
def test_gateway_editor_preserves_registry_attribution_after_save_and_apply(
    tmp_path, monkeypatch, selector,
):
    import karto.viewer as viewer
    from test_oci_registry_mapping import DIGEST, _digest_info, _pod_named

    host = "registry-a.example:5000"
    routes = [{**selector, "server": "registry", "registry": host}]
    settings = gateway_settings(tmp_path, routes=routes)
    driver = r"""
      const out = {};
      const waitFor = async predicate => {
        for (let i = 0; i < 200; i++) {
          if (predicate()) return;
          await new Promise(resolve => setTimeout(resolve, 20));
        }
        throw new Error('editor did not settle: ' + document.getElementById('conn-msg').textContent);
      };
      const card = () => document.querySelector('.tile.gateway');
      const registry = () => [...card().querySelectorAll('label')]
        .find(label => label.textContent.startsWith('Registry attribution')).querySelector('input');
      const savedRoute = async () => (await (await fetch('api/connections')).json())
        .tiles.find(tile => tile.name === 'gateway').routes[0];
      const save = async () => {
        const before = card();
        [...before.querySelectorAll('button')].find(button => button.textContent === 'Save').click();
        await waitFor(() => card() !== before || document.getElementById('conn-msg').classList.contains('err'));
      };
      (async () => {
        try {
          await waitFor(card);
          card().querySelector('input[type="url"]').value += '/edited';
          await save();
          out.roundTrip = await savedRoute();
          out.initialValue = registry().value;
          registry().value = ' https://registry-b.example:5001/ ';
          await save();
          out.edited = await savedRoute();
          out.editedValue = registry().value;
          registry().value = 'registry-b.example/not-a-host';
          await save();
          out.invalid = await savedRoute();
          out.errorMessage = document.getElementById('conn-msg').textContent;
          registry().value = '   ';
          await save();
          out.cleared = await savedRoute();
          registry().value = out.initialValue;
          await save();
          window.confirm = () => true;
          const before = card();
          document.getElementById('apply-btn').click();
          await waitFor(() => card() !== before);
          out.applied = await savedRoute();
        } catch (error) { out.error = String(error); }
        const result = document.createElement('pre');
        result.id = 'browser-result';
        result.textContent = JSON.stringify(out);
        document.body.appendChild(result);
      })();
    """
    page = tmp_path / "viewer.html"
    page.write_text(viewer.PAGE_PATH.read_text().replace(
        "</body>", f"<script>{driver}</script></body>",
    ))
    monkeypatch.setattr(viewer, "PAGE_PATH", page)
    with _live(tmp_path, seed=settings.upstreams) as (live, store, server, port):
        async def scenario():
            return await asyncio.to_thread(
                _run_chrome, f"http://127.0.0.1:{port}/#connections", driver, tmp_path,
            )

        result = _on_loop(server, scenario)
        assert result.get("roundTrip") == routes[0], result
        assert "error" not in result, result
        assert result["initialValue"] == host
        assert result["edited"] == {**selector, "server": "registry", "registry": "registry-b.example:5001"}
        assert result["editedValue"] == "registry-b.example:5001"
        assert result["invalid"] == result["edited"]
        assert "valid OCI registry" in result["errorMessage"]
        assert result["cleared"] == {**selector, "server": "registry"}
        assert result["applied"] == routes[0]
        assert live.runtime.settings.registry_hosts() == {"registry": host}
        live.runtime.mapper.map_call(
            "kubernetes", "pods_get", _pod_named("pod", f"{host}/team/app:v1"),
            call_id="pod", called_at="2026-11-19T17:28:16Z",
        )
        live.runtime.mapper.map_call(
            "registry", "get_image_info", _digest_info("team/app", "v1", DIGEST),
            call_id="info", called_at="2026-11-19T17:28:20Z",
        )
        path = live.runtime.graph_path(start="Pod:mcgp-demo/pod", end_type="ImageDigest")
        assert path["found"]
        assert path["nodes"][1]["key"] == f"{host}/team/app:v1"
        assert path["nodes"][-1]["key"] == DIGEST


def test_gateway_connections_rejects_conflicting_routes_without_mutation(tmp_path):
    with _live(tmp_path, seed=()) as (live, store, server, port):
        async def scenario():
            route = "/api/connections/settings"
            base = {"name": "gateway", "kind": "gateway", "url": "http://127.0.0.1:9/mcp", "enabled": True, "routes": ROUTES}
            assert (await _call(port, "POST", route, base))[0] == 200
            assert (await _call(port, "POST", route, {"connection_mode": "gateway"}))[0] == 200
            for routes in (ROUTES * 2, [{"prefix": "foo_", "server": "missing"}]):
                status, body = await _call(port, "POST", route, {"name": "gateway", "routes": routes})
                assert status == 400, body
                assert [r.as_dict() for r in store.enabled_upstreams()[0].routes] == ROUTES
            status, body = await _call(port, "POST", route, {**base, "name": "second"})
            assert status == 400 and "already" in body
            assert store.row("second") is None
        _on_loop(server, scenario)


def test_gateway_yaml_store_seed_preserves_routes(tmp_path):
    from karto.store import open_store

    settings = gateway_settings(tmp_path)
    store = open_store(tmp_path / "store")
    try:
        store.seed(settings.upstreams)
        assert store.enabled_upstreams() == settings.upstreams
    finally:
        store.close()


@pytest.mark.parametrize("gateway_target", ["github", "kubernetes"])
def test_connection_mode_is_saved_then_applied_without_credential_crossover(tmp_path, gateway_target):
    from karto.store import open_store
    from test_connections import _upstream

    direct_token, gateway_token = "direct-private-token", "gateway-private-token"
    with _upstream(direct_token) as direct_url, _upstream(gateway_token) as gateway_url, _live(tmp_path, seed=()) as (live, store, server, port):
        async def scenario():
            route = "/api/connections/settings"
            for name, url, token, extra in [
                ("github", direct_url, direct_token, {}),
                ("gateway", gateway_url, gateway_token, {"kind": "gateway", "routes": [{"names": ["echo_header"], "server": gateway_target}]}),
            ]:
                status, response = await _call(port, "POST", route, {"name": name, "url": url, "auth_type": "bearer", "token": token, "enabled": True, **extra})
                assert status == 200, response
            status, response = await _call(port, "POST", route, {"name": "github", "kind": "gateway", "routes": []})
            assert status == 400 and store.row("github")["kind"] == "direct"
            assert (await _call(port, "POST", "/api/connections/apply", {}))[0] == 200
            async def assert_transport(mode, token):
                async with Client(live.front) as client:
                    tool = "gateway_echo_header" if mode == "gateway" else "echo_header"
                    result = await client.call_tool(tool, {})
                    assert result.content[0].text == "Bearer " + token
                    if mode == "gateway" and gateway_target != "github":
                        result = await client.call_tool("github_echo_header", {})
                        assert result.content[0].text == "Bearer " + direct_token

            active_mode, active_token = "direct", direct_token
            await assert_transport(active_mode, active_token)
            for mode, name, token in [("gateway", "gateway", gateway_token), ("direct", "github", direct_token)]:
                old_id = live.runtime.run_id
                old_upstreams = live.runtime.settings.upstreams
                status, response = await _call(port, "POST", route, {"connection_mode": mode})
                assert status == 200, response
                view = json.loads(response)
                assert view["connection_mode"] == mode and view["pending"]
                assert _tile(response, "github")["mode_disabled"] == (mode == "gateway" and gateway_target == "github")
                assert _tile(response, gateway_target)["routed_via"] == ("gateway" if mode == "gateway" else None)
                assert live.runtime.run_id == old_id and live.runtime.settings.upstreams == old_upstreams
                await assert_transport(active_mode, active_token)
                status, response = await _call(port, "POST", "/api/connections/test", {"name": name})
                assert status == 200 and json.loads(response)["test"]["ok"], response
                status, response = await _call(port, "POST", "/api/connections/apply", {})
                assert status == 200 and not json.loads(response)["pending"], response
                assert live.runtime.run_id != old_id
                assert live.runtime.settings.connection_mode == mode
                await assert_transport(mode, token)
                active_mode, active_token = mode, token
                assert direct_token not in response and gateway_token not in response
            reopened = open_store(tmp_path / "data")
            try:
                assert reopened.connection_mode == "direct"
                assert reopened.row("github")["secret"] == direct_token
                assert reopened.row("gateway")["secret"] == gateway_token
            finally:
                reopened.close()
            assert (await _call(port, "POST", route, {"connection_mode": "invalid"}))[0] == 400
            assert store.connection_mode == "direct"
        _on_loop(server, scenario)


def test_gateway_route_changes_select_only_enabled_unrouted_direct_tiles_on_apply(tmp_path):
    with _live(tmp_path) as (live, store, server, port):
        async def scenario():
            route = "/api/connections/settings"
            for body in [
                {"name": "hubble", "url": "http://127.0.0.1:9/mcp", "enabled": True},
                {"name": "registry", "url": "http://127.0.0.1:9/mcp", "enabled": False},
                {"name": "gateway", "kind": "gateway", "url": "http://127.0.0.1:9/mcp", "enabled": True,
                 "routes": [{"prefix": "k8s_", "server": "kubernetes"}, {"names": ["alerting_rules_read"], "server": "grafana"}]},
                {"name": "network", "kind": "gateway", "url": "http://127.0.0.1:9/mcp", "enabled": True,
                 "routes": [{"prefix": "flows_", "server": "hubble"}]},
            ]:
                status, response = await _call(port, "POST", route, body)
                assert status == 200, response
            for body, expected, routed in [
                ({"connection_mode": "gateway"}, {"github", "gateway", "network"}, {"kubernetes", "grafana", "hubble"}),
                ({"name": "gateway", "enabled": False}, {"github", "kubernetes", "grafana", "network"}, {"hubble"}),
                ({"name": "gateway", "enabled": True, "routes": []}, {"github", "kubernetes", "grafana", "gateway", "network"}, {"hubble"}),
                ({"name": "gateway", "routes": [{"prefix": "k8s_", "server": "kubernetes"}]}, {"github", "grafana", "gateway", "network"}, {"kubernetes", "hubble"}),
                ({"name": "github", "enabled": False}, {"grafana", "gateway", "network"}, {"kubernetes", "hubble"}),
                ({"name": "network", "enabled": False}, {"grafana", "hubble", "gateway"}, {"kubernetes"}),
                ({"connection_mode": "direct"}, {"kubernetes", "grafana", "hubble"}, set()),
            ]:
                previous = live.runtime.settings.upstreams
                status, response = await _call(port, "POST", route, body)
                assert status == 200 and json.loads(response)["pending"], response
                assert live.runtime.settings.upstreams == previous
                for name in ("github", "kubernetes", "grafana", "hubble", "registry"):
                    tile = _tile(response, name)
                    assert tile["mode_disabled"] == (name in routed)
                    assert bool(tile["routed_via"]) == (name in routed)
                await live.new_session()
                assert live.runtime.settings.upstreams == previous
                status, response = await _call(port, "POST", "/api/connections/apply", {})
                assert status == 200 and not json.loads(response)["pending"], response
                assert {u.name for u in live.runtime.settings.upstreams} == expected
                assert {t["name"] for t in json.loads(response)["tiles"] if t["active"]} == expected
        _on_loop(server, scenario)


def test_gateway_schema_drift_refused_until_new_session(tmp_path):
    marker = tmp_path / "drift"
    with gateway_server("--drift", marker) as url:
        live = LiveSession(gateway_settings(tmp_path, url))
        async def scenario():
            async with Client(live.front) as client:
                args = {"owner": "demo", "repo": "shop", "sha": SHA}
                await client.call_tool("gateway_github_get_commit", args)
                marker.touch()
                await client.list_tools()
                refused = await client.call_tool("gateway_github_get_commit", args, raise_on_error=False)
                assert refused.is_error and "changed after the session started" in refused.content[0].text
                await live.new_session()
                assert not (await client.call_tool("gateway_github_get_commit", args)).is_error
            await live.runtime.stop_upstreams()
        try:
            asyncio.run(scenario())
        finally:
            live.close()
