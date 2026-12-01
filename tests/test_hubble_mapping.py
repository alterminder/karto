from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
import yaml
from fastmcp import Client

from karto.config import build_runtime
from karto.graph import SessionGraph
from karto.graph_tools import GraphPathTool
from karto.mapper import Mapper, load_mappings, parse_payload
from karto.snapshot import session_snapshot

ROOT = Path(__file__).resolve().parents[1]
FLOW_KEY = "shop/checkout-7f9c/shop/payments-9a1b/8080/DROPPED/POLICY_DENIED"


def test_flow_mapping_joins_both_endpoints_and_keeps_denial_evidence():
    assert (ROOT / "mappings/hubble.yaml").exists(), "Flow mapping is not implemented"
    mapping = load_mappings(ROOT / "mappings")
    fixture = json.loads((ROOT / "fixtures/hubble/flows_summary.json").read_text())
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping)
        mapper.map_call("hubble", "flows_summary", parse_payload(fixture["content"][0]["text"]), call_id="flow", called_at="2026-11-15T10:20:00Z")
        assert graph.node_keys("Flow") == [FLOW_KEY]
        for namespace, name in (("shop", "checkout-7f9c"), ("shop", "payments-9a1b"), ("other", "payments-9a1b")):
            mapper.map_call("kubernetes", "pods_get", {"metadata": {"namespace": namespace, "name": name}}, call_id=f"{namespace}-{name}", called_at="2026-11-15T10:20:00Z")
        tool = GraphPathTool(graph, mapper)
        for endpoint, edge in (("checkout-7f9c", "FROM_POD"), ("payments-9a1b", "TO_POD")):
            path = tool(start=f"Flow:{FLOW_KEY}", end=f"Pod:shop/{endpoint}")
            assert path["found"]
            assert [hop["type"] for hop in path["edges"]] == [edge]
            assert path["edges"][0]["calls"]
        assert not tool(start=f"Flow:{FLOW_KEY}", end="Pod:other/payments-9a1b")["found"]
        props = graph.db.execute("MATCH (f:Flow) RETURN properties(f) AS p").fetchall()[0]["p"]
        assert props["count"] == 3 and props["protocol"] == "TCP"
        assert props["time"] == "2026-11-15T10:12:00Z" and props["time_meaning"] == "last_seen"
        assert props["first_seen"] == "2026-11-15T10:10:00Z"
        assert props["drop_reason_desc"] == "POLICY_DENIED"
        assert props["egress_denied_by"] == ["shop/deny-payments"]


@pytest.mark.parametrize("tool", ["resources_get", "resources_list"])
@pytest.mark.parametrize("kind,version,selector", [
    ("CiliumNetworkPolicy", "cilium.io/v2", "endpointSelector"),
    ("NetworkPolicy", "networking.k8s.io/v1", "podSelector"),
])
def test_policy_resources_map_bounded_selector_counts_and_creation_time(tool, kind, version, selector):
    record = {"kind": kind, "apiVersion": version,
              "metadata": {"namespace": "shop", "name": "deny-payments", "creationTimestamp": "2026-11-15T10:09:00Z"},
              "spec": {selector: {"matchLabels": {"app": "checkout", "large": "x" * 2000}}, "ingress": [{}, {}]}}
    payload = record if tool == "resources_get" else [record, {**record, "apiVersion": "unreviewed/v1"}]
    with SessionGraph() as graph:
        mapper = Mapper(graph, load_mappings(ROOT / "mappings"))
        mapper.map_call("kubernetes", tool, payload, call_id="policy", called_at="2026-11-15T10:20:00Z")
        assert graph.node_keys("Policy") == ["shop/deny-payments"]
        props = graph.db.execute("MATCH (p:Policy) RETURN properties(p) AS p").fetchall()[0]["p"]
        assert props["kind"] == kind
        assert props["selector_summary"].startswith('{"matchLabels":{"app":"checkout"')
        assert len(props["selector_summary"]) == 1000
        assert props["ingress_rule_count"] == 2 and props["egress_rule_count"] == 0
        assert props["time"] == "2026-11-15T10:09:00Z" and props["time_meaning"] == "created_at"


def test_cilium_multi_rule_policy_summarizes_all_selectors_and_allow_deny_counts():
    record = {"apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy",
              "metadata": {"namespace": "shop", "name": "multi"},
              "specs": [
                  {"endpointSelector": {"matchLabels": {"app": "checkout"}}, "ingress": [{}], "egressDeny": [{}, {}]},
                  {"endpointSelector": {"matchLabels": {"app": "payments"}}, "ingressDeny": [{}], "egress": [{}]},
              ]}
    with SessionGraph() as graph:
        Mapper(graph, load_mappings(ROOT / "mappings")).map_call("kubernetes", "resources_get", record, call_id="policy", called_at="2026-11-15T10:20:00Z")
        props = graph.db.execute("MATCH (p:Policy) RETURN properties(p) AS p").fetchall()[0]["p"]
        assert json.loads(props["selector_summary"]) == [{"matchLabels": {"app": "checkout"}}, {"matchLabels": {"app": "payments"}}]
        assert props["ingress_rule_count"] == 2 and props["egress_rule_count"] == 3
        assert "time" not in props


@pytest.mark.parametrize("policy_first", [True, False])
def test_denial_joins_fan_out_to_exact_namespaced_policies(policy_first):
    policies = [{"kind": "CiliumNetworkPolicy", "apiVersion": "cilium.io/v2", "metadata": {"namespace": namespace, "name": name}, "spec": {}}
                for namespace, name in [("shop", "deny-payments"), ("shop", "deny-ingress"), ("other", "deny-payments")]]
    fixture = json.loads((ROOT / "fixtures/hubble/flows_summary.json").read_text())
    flows = parse_payload(fixture["content"][0]["text"])
    flows[0]["ingress_denied_by"] = ["shop/deny-ingress", "deny-payments", "[REDACTED]/deny-payments"]
    flows[0]["egress_denied_by"] = ["shop/deny-payments", "shop/not-fetched"]
    with SessionGraph() as graph:
        mapper = Mapper(graph, load_mappings(ROOT / "mappings"))
        calls = [("kubernetes", "resources_list", policies), ("hubble", "flows_summary", flows)]
        for server, tool, payload in calls if policy_first else reversed(calls):
            mapper.map_call(server, tool, payload, call_id=server, called_at="2026-11-15T10:20:00Z")
        path_tool = GraphPathTool(graph, mapper)
        for name in ("deny-payments", "deny-ingress"):
            path = path_tool(start=f"Flow:{FLOW_KEY}", end=f"Policy:shop/{name}")
            assert path["found"] and path["edges"][0]["type"] == "DENIED_BY"
            assert path["edges"][0]["calls"]
        assert not path_tool(start=f"Flow:{FLOW_KEY}", end="Policy:other/deny-payments")["found"]
        assert graph.node_keys("Policy") == ["other/deny-payments", "shop/deny-ingress", "shop/deny-payments"]


def test_dns_flow_summary_maps_drop_reason_and_dns_query_without_policy_links():
    row = {"src_namespace": "mcgp-demo", "src_pod": "hubble-mcp-1", "dst_namespace": "kube-system", "dst_pod": "coredns-5d9c",
           "port": 53, "protocol": "UDP", "verdict": "DROPPED", "drop_reason": 0, "drop_reason_desc": "",
           "dns_query": "bogus.example.com.", "dns_rcodes": [], "dns_qtypes": ["A"],
           "count": 2, "first_seen": "2026-11-18T10:12:00Z", "last_seen": "2026-11-18T10:12:01Z",
           "ingress_denied_by": [], "egress_denied_by": []}
    with SessionGraph() as graph:
        Mapper(graph, load_mappings(ROOT / "mappings")).map_call("hubble", "flows_summary", [row], call_id="dns-flow", called_at="2026-11-18T10:20:00Z")
        assert len(graph.node_keys("Flow")) == 1
        props = graph.db.execute("MATCH (f:Flow) RETURN properties(f) AS p").fetchall()[0]["p"]
        assert props["dns_query"] == "bogus.example.com." and props["drop_reason"] == 0
        # An L7 DNS denial reports no denying policy: no policy link is invented.
        assert not graph.node_keys("Policy")


def test_two_dns_names_on_one_5_tuple_map_two_flow_nodes():
    base = {"src_namespace": "mcgp-demo", "src_pod": "hubble-mcp-1", "dst_namespace": "kube-system", "dst_pod": "coredns-5d9c",
            "port": 53, "protocol": "UDP", "verdict": "DROPPED", "drop_reason": 0, "drop_reason_desc": "",
            "dns_rcodes": [], "dns_qtypes": ["A"],
            "count": 1, "first_seen": "2026-11-18T10:12:00Z", "last_seen": "2026-11-18T10:12:01Z",
            "ingress_denied_by": [], "egress_denied_by": []}
    names = ("one.example.com.", "two.example.com.")
    rows = [{**base, "dns_query": name} for name in names]
    with SessionGraph() as graph:
        Mapper(graph, load_mappings(ROOT / "mappings")).map_call("hubble", "flows_summary", rows, call_id="dns-names", called_at="2026-11-18T10:20:00Z")
        plain_key = ["mcgp-demo", "hubble-mcp-1", "kube-system", "coredns-5d9c", "53", "DROPPED", ""]
        assert sorted(graph.node_keys("Flow")) == sorted("/".join([*plain_key, name]) for name in names)
        mapped = graph.db.execute("MATCH (f:Flow) RETURN properties(f) AS p").fetchall()
        assert sorted(row["p"]["dns_query"] for row in mapped) == sorted(names)


def test_non_dns_flow_keeps_the_plain_flow_key():
    fixture = json.loads((ROOT / "fixtures/hubble/flows_summary.json").read_text())
    rows = parse_payload(fixture["content"][0]["text"])
    rows.append({**rows[0], "dns_query": ""})
    with SessionGraph() as graph:
        Mapper(graph, load_mappings(ROOT / "mappings")).map_call("hubble", "flows_summary", rows, call_id="plain", called_at="2026-11-15T10:20:00Z")
        assert graph.node_keys("Flow") == [FLOW_KEY]


@pytest.fixture
def hubble_runtime(tmp_path):
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump({"mappings": str(ROOT / "mappings"), "repository": "demo/shop", "upstreams": {name: {"prefix": name, "command": [sys.executable, "-m", "karto.stubs.fixtures", name]} for name in ("hubble", "kubernetes", "github")}}))
    runtime = build_runtime(config, evidence_root=tmp_path / "evidence")
    yield runtime
    runtime.close()


def test_replay_denial_policy_and_flow_are_context_only_in_fix_scope(hubble_runtime):
    runtime = hubble_runtime
    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool("hubble_flows_summary", {"namespace": "shop", "pod": "checkout-7f9c", "verdict": "DROPPED"})
            assert runtime.graph.node_keys("Flow") == [FLOW_KEY]
            await client.call_tool("hubble_flows_summary", {"namespace": "other"})
            await client.call_tool("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"})
            await client.call_tool("kubernetes_pods_get", {"namespace": "shop", "name": "payments-9a1b"})
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("github_pull_request_read", {"owner": "demo", "repo": "shop", "pullNumber": 42, "method": "get"})
            path = (await client.call_tool("graph_path", {"start": f"Flow:{FLOW_KEY}", "end": {"type": "Pod", "key": "shop/payments-9a1b"}, "question": "Is Cilium blocking checkout to payments?"})).data
            assert path["found"] and path["edges"][0]["type"] == "TO_POD"
            await client.call_tool("kubernetes_resources_list", {"apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy", "namespace": "other"})
            assert not runtime.graph.node_keys("Policy")
            await client.call_tool("kubernetes_resources_get", {"apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy", "namespace": "shop", "name": "deny-payments"})
            policy_path = (await client.call_tool("graph_path", {"start": f"Flow:{FLOW_KEY}", "end_type": "Policy"})).data
            assert policy_path["found"] and policy_path["edges"][0]["type"] == "DENIED_BY"
            await client.call_tool("graph_path", {"start": "Policy:shop/deny-payments", "end_type": "PullRequest"})
            scope = (await client.call_tool("fix_scope", {})).data
            for label in ("Flow", "Policy"):
                node = next(node for node in scope["nodes"] if node["type"] == label)
                assert node["role"] == "context"
            assert not any(read["tool"].startswith("resources_") for read in scope["allowed_reads"])
            assert not any(read["server"] == "hubble" for read in scope["allowed_reads"])
            return session_snapshot(runtime)
    snap = asyncio.run(scenario())
    assert any(node["labels"] == ["Flow"] for node in snap["nodes"])


def test_flow_and_policy_cards_in_browser(hubble_runtime, tmp_path):
    from test_viewer_focus import CHROME, _browser_result

    if not CHROME.exists():
        pytest.skip("headless Chrome is not installed")
    runtime = hubble_runtime
    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool("hubble_flows_summary", {"namespace": "shop"})
            await client.call_tool("kubernetes_pods_get", {"namespace": "shop", "name": "payments-9a1b"})
            await client.call_tool("kubernetes_resources_list", {"apiVersion": "cilium.io/v2", "kind": "CiliumNetworkPolicy", "namespace": "shop"})
            await client.call_tool("graph_path", {"start": f"Flow:{FLOW_KEY}", "end": {"type": "Policy", "key": "shop/deny-payments"}})
            return session_snapshot(runtime)
    snap = asyncio.run(scenario())
    driver = r"""
    setTimeout(() => {
      const srv = n => (n.querySelector('.server-ic title') || n.querySelector('.server')).textContent;
      const flow = [...document.querySelectorAll('#graph .node')].find(n => n.dataset.key.includes('POLICY_DENIED'));
      const result = {time: flow.querySelector('.source-time').textContent, server: srv(flow), color: getComputedStyle(flow.querySelector('rect.body')).stroke};
      flow.focus();
      result.tooltip = document.querySelector('#tip').textContent;
      const policy = [...document.querySelectorAll('#graph .node')].find(n => n.dataset.key === 'shop/deny-payments');
      result.policy = {time: policy.querySelector('.source-time').textContent, server: srv(policy), color: getComputedStyle(policy.querySelector('rect.body')).stroke};
      policy.focus();
      result.policy.tooltip = document.querySelector('#tip').textContent;
      document.querySelector('#toggle-focus').click();
      result.columns = [...document.querySelectorAll('.colhead')].map(n => n.textContent);
      document.querySelector('[data-theme-set="light"]').click();
      result.theme = document.documentElement.dataset.theme;
      const out = document.createElement('pre'); out.id = 'browser-result';
      out.textContent = JSON.stringify(result); document.body.appendChild(out);
    }, 1800);
    """
    result = _browser_result(snap, driver, tmp_path)
    assert result['time'] == 'last dropped 10:12'
    assert result['server'] == 'Hubble'
    assert result['color'] != 'rgb(151, 162, 179)'
    assert result['columns'] == ['Flow', 'Policy', 'Pod', 'ImageTag']
    assert result['policy']['time'] == 'created 10:09'
    assert result['policy']['server'] == 'Kubernetes'
    assert result['policy']['color'] != 'rgb(151, 162, 179)'
    assert 'CiliumNetworkPolicy' in result['policy']['tooltip'] and 'checkout' in result['policy']['tooltip']
    assert 'shop/deny-payments' in result['tooltip'] and 'POLICY_DENIED' in result['tooltip']
    assert result['theme'] == 'light'
