from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
from fastmcp import Client
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
RAW = {
    "flow": {
        "time": "2026-11-15T10:12:00Z",
        "verdict": "DROPPED",
        "drop_reason_desc": "POLICY_DENIED",
        "traffic_direction": "EGRESS",
        "source": {"namespace": "shop", "pod_name": "checkout-7f9c", "labels": ["k8s:app=checkout"]},
        "destination": {"namespace": "shop", "pod_name": "payments-9a1b", "labels": ["k8s:app=payments"]},
        "l4": {"TCP": {"source_port": 43210, "destination_port": 8080}},
        "egress_denied_by": [{"name": "deny-payments", "namespace": "shop", "kind": "CiliumNetworkPolicy"}],
    }
}

# Sample jsonpb lines in the shapes the pinned Hubble CLI v1.20.4 emits (the
# CLI vendors cilium/cilium api/v1/flow/flow.proto and marshals each envelope
# with protojson UseProtoNames, api/v1/flow/flow.pb.json.go):
# - L3/L4 drop: envelope from hubble/pkg/printer/printer_test.go "jsonpb" golden
#   (event_type {type:1, sub_type:133}, is_reply false). drop_reason 133 with
#   drop_reason_desc "POLICY_DENIED" is set for every drop notify by
#   pkg/hubble/parser/threefour/parser.go (code = SubType, name from the
#   DropReason enum in flow.proto).
# - L7 DNS proxy denial: pkg/hubble/parser/seven/parser.go sets verdict DROPPED,
#   drop_reason 0 and drop_reason_desc DROP_REASON_UNKNOWN (both omitted on the
#   wire as proto3 defaults), event_type {type:129} (MessageTypeAccessLog,
#   pkg/monitor/api/types.go) and is_reply false on requests; the request branch
#   of pkg/hubble/parser/seven/dns.go keeps only query, observation_source and
#   qtypes.
# - forwarded DNS reply: the response branch of seven/dns.go (query, ips, ttl,
#   cnames, observation_source, rcode, qtypes, rrtypes), is_reply true; rcode 0
#   (NOERROR) is omitted on the wire, so a non-zero rcode (e.g. 3 NXDOMAIN)
#   is what a sample shows.
L34_POLICY_DROP = {
    "flow": {
        "time": "2026-11-15T10:12:00Z",
        "verdict": "DROPPED",
        "drop_reason": 133,
        "drop_reason_desc": "POLICY_DENIED",
        "IP": {"source": "1.1.1.1", "destination": "2.2.2.2"},
        "l4": {"TCP": {"source_port": 31793, "destination_port": 8080}},
        "source": {"namespace": "shop", "pod_name": "checkout-7f9c", "identity": 4},
        "destination": {"namespace": "shop", "pod_name": "payments-9a1b", "identity": 12345},
        "Type": "L3_L4",
        "node_name": "k8s1",
        "event_type": {"type": 1, "sub_type": 133},
        "is_reply": False,
    }
}
DNS_PROXY_DENIAL = {
    "flow": {
        "time": "2026-11-15T10:12:01Z",
        "verdict": "DROPPED",
        "Type": "L7",
        "l7": {"type": "REQUEST", "dns": {"query": "bogus.example.com.", "observation_source": "proxy", "qtypes": ["A"]}},
        "event_type": {"type": 129},
        "is_reply": False,
        "traffic_direction": "EGRESS",
        "source": {"namespace": "shop", "pod_name": "checkout-7f9c"},
        "destination": {"namespace": "kube-system", "pod_name": "coredns-5d9c"},
    }
}
DNS_FORWARDED_REPLY = {
    "flow": {
        "time": "2026-11-15T10:12:02Z",
        "verdict": "FORWARDED",
        "Type": "L7",
        "l7": {"type": "RESPONSE", "dns": {"query": "bogus.example.com.", "ips": ["10.0.1.30"], "ttl": 5,
                                            "observation_source": "proxy", "rcode": 3, "qtypes": ["A"], "rrtypes": ["A"]}},
        "event_type": {"type": 129},
        "is_reply": True,
        "traffic_direction": "EGRESS",
        "source": {"namespace": "shop", "pod_name": "checkout-7f9c"},
        "destination": {"namespace": "kube-system", "pod_name": "coredns-5d9c"},
    }
}
# DNS reply with rcode omitted: the marshaller (flow.pb.json.go, protojson
# without EmitUnpopulated) leaves the proto3 default 0 (NOERROR) unemitted,
# while seven/dns.go sets rcode for every response record. is_reply marks a
# reply observation (flow.proto: a message (L7) in the reply direction).
DNS_NOERROR_REPLY = {
    "flow": {
        "time": "2026-11-15T10:12:03Z",
        "verdict": "FORWARDED",
        "Type": "L7",
        "l7": {"type": "RESPONSE", "dns": {"query": "bogus.example.com.", "ips": ["10.0.1.30"], "ttl": 5,
                                            "observation_source": "proxy", "qtypes": ["A"], "rrtypes": ["A"]}},
        "event_type": {"type": 129},
        "is_reply": True,
        "traffic_direction": "EGRESS",
        "source": {"namespace": "shop", "pod_name": "checkout-7f9c"},
        "destination": {"namespace": "kube-system", "pod_name": "coredns-5d9c"},
    }
}


@pytest.fixture
def server_module():
    path = ROOT / "contrib/hubble-mcp/server.py"
    assert path.exists(), "standalone read-only Hubble server is not implemented"
    spec = importlib.util.spec_from_file_location("hubble_server", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    output = tmp_path / "flows.jsonl"
    args = tmp_path / "args.json"
    executable = tmp_path / "hubble"
    executable.write_text(
        f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
        f"Path({str(args)!r}).write_text(json.dumps(sys.argv[1:]))\n"
        f"sys.stdout.write(Path({str(output)!r}).read_text())\n"
    )
    executable.chmod(0o700)
    output.write_text(json.dumps(RAW) + "\n")
    monkeypatch.setenv("HUBBLE_CLI", str(executable))
    monkeypatch.setenv("HUBBLE_RELAY", "relay.test:4245")
    monkeypatch.delenv("MCP_HUBBLE_SERVER_TOKEN", raising=False)
    return output, args


def call(module, tool="flows_query", **filters):
    async def run():
        async with Client(module.create_server()) as client:
            return await client.call_tool(tool, {"namespace": "shop", **filters})
    return asyncio.run(run())


def test_query_returns_bounded_flow_evidence_and_exact_pod_filters(server_module, fake_cli):
    output, args = fake_cli
    other = json.loads(json.dumps(RAW))
    other["flow"]["source"]["pod_name"] = "checkout-7f9c-other"
    output.write_text("\n".join(json.dumps(row) for row in [other, RAW, RAW]) + "\n")
    rows = call(server_module, pod="checkout-7f9c", to_pod="payments-9a1b", verdict="DROPPED", since="10m", limit=1).data
    assert len(rows) == 1
    flow = rows[0]
    assert flow["time"] == "2026-11-15T10:12:00Z"
    assert flow["verdict"] == "DROPPED" and flow["drop_reason_desc"] == "POLICY_DENIED"
    assert flow["traffic_direction"] == "EGRESS"
    assert flow["source"] == {"namespace": "shop", "pod": "checkout-7f9c", "labels": ["k8s:app=checkout"], "port": 43210, "protocol": "TCP"}
    assert flow["destination"]["port"] == 8080
    assert flow["egress_denied_by"] == ["shop/deny-payments"]
    argv = json.loads(args.read_text())
    assert argv[0] == "observe" and "--follow" not in argv and "--all" not in argv
    assert argv[argv.index("--from-namespace") + 1] == "shop"
    assert argv[argv.index("--from-pod") + 1] == "shop/checkout-7f9c"
    assert argv[argv.index("--to-pod") + 1] == "shop/payments-9a1b"
    assert argv[argv.index("--last") + 1] == "1"
    assert "--port-forward=false" in argv


@pytest.mark.parametrize("first_seen, last_seen", [
    ("2026-11-15T10:10:00Z", "2026-11-15T10:12:00Z"),
    ("2026-11-15T10:12:00.000000001Z", "2026-11-15T10:12:00.000000002Z"),
    ("2026-11-15T10:12:00.1Z", "2026-11-15T10:12:00.100000001Z"),
    ("2026-11-15T10:12:00Z", "2026-11-15T10:12:00.000000001Z"),
    ("2026-11-15T11:12:00.000000001+01:00", "2026-11-15T10:12:00.000000002Z"),
    ("2026-11-15T09:12:00.1-01:00", "2026-11-15T10:12:00.100000001Z"),
    ("2026-11-15T10:12:00.9Z", "2026-11-15T11:12:01.1+01:00"),
])
@pytest.mark.parametrize("newest_first", [False, True])
def test_summary_aggregates_times_counts_and_policy_names(server_module, fake_cli, first_seen, last_seen, newest_first):
    output, _ = fake_cli
    older = json.loads(json.dumps(RAW))
    older["flow"]["time"] = first_seen
    older["flow"]["egress_denied_by"] = [{"name": "deny-other", "namespace": "shop"}]
    newer = json.loads(json.dumps(RAW))
    newer["flow"]["time"] = last_seen
    forwarded = json.loads(json.dumps(RAW))
    forwarded["flow"].update(verdict="FORWARDED", drop_reason_desc="")
    flows = [newer, older] if newest_first else [older, newer]
    output.write_text("\n".join(json.dumps(row) for row in [*flows, forwarded]) + "\n")
    rows = call(server_module, "flows_summary").data
    assert len(rows) == 2
    dropped = next(row for row in rows if row["verdict"] == "DROPPED")
    assert dropped["count"] == 2
    assert dropped["first_seen"] == first_seen
    assert dropped["last_seen"] == last_seen
    assert dropped["port"] == 8080 and dropped["protocol"] == "TCP"
    assert dropped["src_namespace"] == "shop" and dropped["dst_pod"] == "payments-9a1b"
    assert dropped["egress_denied_by"] == ["shop/deny-other", "shop/deny-payments"]


@pytest.mark.parametrize("filters", [
    {"namespace": ""}, {"namespace": "shop;touch /tmp/x"}, {"pod": "--all"},
    {"pod": "shop/checkout"}, {"limit": 0}, {"limit": 1001},
    {"since": "25h"}, {"since": "0m"}, {"since": "yesterday"}, {"verdict": "UNKNOWN"},
])
def test_invalid_filters_never_execute_cli(server_module, fake_cli, filters):
    _, args = fake_cli
    with pytest.raises(Exception):
        call(server_module, **filters)
    assert not args.exists()


def test_jsonpb_camel_case_l7_and_non_flow_records(server_module, fake_cli):
    output, _ = fake_cli
    flow = json.loads(json.dumps(RAW["flow"]))
    flow["dropReasonDesc"] = flow.pop("drop_reason_desc")
    flow["trafficDirection"] = flow.pop("traffic_direction")
    flow["egressDeniedBy"] = flow.pop("egress_denied_by")
    for endpoint in (flow["source"], flow["destination"]):
        endpoint["podName"] = endpoint.pop("pod_name")
    flow["l4"] = {"UDP": {"sourcePort": 43210, "destinationPort": 53}}
    flow["l7"] = {"dns": {"query": "payments.shop.svc.cluster.local"}, "type": "REQUEST"}
    output.write_text(json.dumps({"node_status": {"state_change": "CONNECTED"}}) + "\n" + json.dumps({"flow": flow}) + "\n")
    row = call(server_module).data[0]
    assert row["destination"]["protocol"] == "UDP" and row["destination"]["port"] == 53
    assert "payments.shop.svc.cluster.local" in row["l7_summary"]
    assert row["l7_type"] == "REQUEST" and row["dns_query"] == "payments.shop.svc.cluster.local"
    assert row["egress_denied_by"] == ["shop/deny-payments"]


def test_upstream_l3_l4_drop_dns_denial_and_dns_reply_shapes(server_module, fake_cli):
    output, _ = fake_cli
    output.write_text("\n".join(json.dumps(row) for row in (L34_POLICY_DROP, DNS_PROXY_DENIAL, DNS_FORWARDED_REPLY)) + "\n")
    l34, denial, reply = call(server_module).data
    assert l34["verdict"] == "DROPPED" and l34["drop_reason"] == 133
    assert l34["drop_reason_desc"] == "POLICY_DENIED"
    assert l34["event_type"] == 1 and l34["is_reply"] is False
    assert l34["l7_type"] == "" and l34["dns_query"] == "" and l34["dns_rcodes"] == []
    # L7 DNS proxy denial: the wire carries no drop reason (DROP_REASON_UNKNOWN).
    assert denial["verdict"] == "DROPPED" and denial["drop_reason"] == 0 and denial["drop_reason_desc"] == ""
    assert denial["event_type"] == 129 and denial["is_reply"] is False and denial["l7_type"] == "REQUEST"
    assert denial["dns_query"] == "bogus.example.com." and denial["dns_qtypes"] == ["A"] and denial["dns_rcodes"] == []
    assert reply["verdict"] == "FORWARDED" and reply["is_reply"] is True and reply["l7_type"] == "RESPONSE"
    assert reply["dns_query"] == "bogus.example.com." and reply["dns_rcodes"] == [3] and reply["dns_qtypes"] == ["A"]


def test_dns_response_with_omitted_rcode_reports_noerror(server_module, fake_cli):
    output, _ = fake_cli
    reply_only = json.loads(json.dumps(DNS_NOERROR_REPLY))
    del reply_only["flow"]["l7"]["type"]  # is_reply alone marks the reply observation
    output.write_text("\n".join(json.dumps(row) for row in (DNS_NOERROR_REPLY, reply_only, DNS_FORWARDED_REPLY, DNS_PROXY_DENIAL)) + "\n")
    rows = call(server_module).data
    assert [row["dns_rcodes"] for row in rows] == [[0], [0], [3], []]
    summary = call(server_module, "flows_summary").data
    by_verdict = {row["verdict"]: row["dns_rcodes"] for row in summary}
    # one group of NOERROR and NXDOMAIN replies keeps both codes
    assert by_verdict["FORWARDED"] == [0, 3] and by_verdict["DROPPED"] == []


def test_summary_groups_dropped_dns_by_query_name(server_module, fake_cli):
    output, _ = fake_cli
    other_name = json.loads(json.dumps(DNS_PROXY_DENIAL))
    other_name["flow"]["l7"]["dns"] = {"query": "other.example.com.", "observation_source": "proxy", "qtypes": ["AAAA"]}
    output.write_text("\n".join(json.dumps(row) for row in (DNS_PROXY_DENIAL, DNS_PROXY_DENIAL, other_name, DNS_FORWARDED_REPLY, L34_POLICY_DROP)) + "\n")
    rows = call(server_module, "flows_summary").data
    assert len(rows) == 4
    dropped = [row for row in rows if row["verdict"] == "DROPPED"]
    by_name = {row["dns_query"]: row for row in dropped}
    assert by_name["bogus.example.com."]["count"] == 2 and by_name["bogus.example.com."]["dns_qtypes"] == ["A"]
    assert by_name["other.example.com."]["count"] == 1 and by_name["other.example.com."]["dns_qtypes"] == ["AAAA"]
    plain = by_name[""]
    assert plain["count"] == 1 and plain["drop_reason"] == 133 and plain["drop_reason_desc"] == "POLICY_DENIED"
    forwarded = next(row for row in rows if row["verdict"] == "FORWARDED")
    assert forwarded["dns_query"] == "bogus.example.com." and forwarded["dns_rcodes"] == [3]


def test_malformed_output_and_byte_caps_are_errors(server_module, fake_cli):
    output, _ = fake_cli
    notices = (json.dumps({"node_status": {"message": "x" * (128 * 1024)}}) + "\n") * 65
    for text in ("not json\n", '{"flow":[]}\n', 'x' * (300 * 1024), notices):
        output.write_text(text)
        with pytest.raises(Exception, match="Hubble"):
            call(server_module)


@pytest.mark.parametrize("action, message", [
    ("sys.exit(17)", "Hubble observe failed"),
    ("time.sleep(45)", "Hubble query timed out after 1 seconds"),
])
def test_failed_or_timed_out_cli_is_reaped_without_exposing_stderr(
    server_module, fake_cli, tmp_path, monkeypatch, action, message
):
    monkeypatch.setattr(server_module, "QUERY_TIMEOUT", 1)
    executable = Path(os.environ["HUBBLE_CLI"])
    pid_file = tmp_path / "pid"
    executable.write_text(
        f"#!{sys.executable}\nimport os, sys, time\nfrom pathlib import Path\n"
        f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        f"sys.stderr.write('private-relay-diagnostic')\nsys.stderr.flush()\n{action}\n"
    )
    with pytest.raises(Exception, match=message) as error:
        call(server_module)
    assert "private-relay-diagnostic" not in str(error.value)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_http_requires_exact_bearer_token(server_module, fake_cli, monkeypatch):
    monkeypatch.setenv("MCP_HUBBLE_SERVER_TOKEN", "unit-test-secret")
    app = server_module.create_server().http_app(stateless_http=True)
    request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}}
    with TestClient(app) as client:
        for auth in (None, "Bearer wrong", "Basic unit-test-secret"):
            headers = {"Accept": "application/json, text/event-stream"}
            if auth:
                headers["Authorization"] = auth
            assert client.post("/mcp", json=request, headers=headers).status_code == 401
        headers["Authorization"] = "Bearer unit-test-secret"
        response = client.post("/mcp", json=request, headers=headers)
        assert response.status_code == 200


def test_stdio_exposes_only_read_tools(server_module, fake_cli):
    async def run():
        async with Client({"mcpServers": {"hubble": {"command": sys.executable, "args": [str(ROOT / "contrib/hubble-mcp/server.py"), "--stdio"], "env": {"HUBBLE_CLI": os.environ["HUBBLE_CLI"], "HUBBLE_RELAY": "relay.test:4245"}}}}) as client:
            tools = await client.list_tools()
            assert {tool.name for tool in tools} == {"flows_query", "flows_summary"}
            assert all(tool.annotations.read_only_hint is True for tool in tools)
            result = await client.call_tool("flows_summary", {"namespace": "shop"})
            assert result.data[0]["count"] == 1
    asyncio.run(run())
