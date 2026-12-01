"""``karto spike`` checks: Relate path queries, file store, proxy middleware, latency."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any, Mapping

import relate

from .bench import LatencyStats, benchmark_upserts, latency_within_gate
from .graph import PathResult, SessionGraph, preflight_query_type
from .proxy import CallRecorder, build_proxy, stub_config

CALLS = {
    "github-1": ("github", "get_pull_request", "2026-11-15T10:01:01Z"),
    "kubernetes-1": ("kubernetes", "pods_list", "2026-11-15T10:03:01Z"),
}

DEMO_NODE_COUNT = 7  # five domain nodes plus two ToolCall nodes
DEMO_EDGE_COUNT = 8  # four graph edges plus four OBSERVED edges

REQUIRED_QUERY_TYPES = {"read": "r", "write": "w", "schema": "s"}


def seed_demo_records(graph: SessionGraph) -> None:
    """Fixed demo-shaped records. This is spike data, not the YAML mapper."""
    graph.upsert_node(
        "PullRequest", "pr-42", number=42, title="Checkout: apply tax before discount"
    )
    graph.upsert_node(
        "Commit", "sha-a1b2c3d", sha="a1b2c3d", merged_at="2026-11-15T10:01:00Z"
    )
    graph.upsert_node("ImageTag", "tag-a1b2c3d", tag="a1b2c3d")
    graph.upsert_node(
        "Pod",
        "pod-checkout-7f9c",
        name="checkout-7f9c",
        namespace="default",
        started_at="2026-11-15T10:03:00Z",
    )
    graph.upsert_node(
        "Alert", "alert-1", name="checkout 5xx", started_at="2026-11-15T10:05:00Z"
    )

    for call_id, (server, tool, called_at) in CALLS.items():
        graph.upsert_tool_call(
            call_id,
            src_server=server,
            src_tool=tool,
            called_at=called_at,
            mapping_rev="spike",
        )
    graph.observe("github-1", "PullRequest", "pr-42")
    graph.observe("github-1", "Commit", "sha-a1b2c3d")
    graph.observe("kubernetes-1", "Pod", "pod-checkout-7f9c")
    graph.observe("kubernetes-1", "ImageTag", "tag-a1b2c3d")

    graph.upsert_edge(
        "Commit", "sha-a1b2c3d", "PullRequest", "pr-42", "MERGED_VIA", "github-1"
    )
    graph.upsert_edge(
        "ImageTag",
        "tag-a1b2c3d",
        "Commit",
        "sha-a1b2c3d",
        "BUILT_FROM",
        "kubernetes-1",
        {"join_key": "ImageTag.tag == Commit.sha"},
    )
    graph.upsert_edge(
        "Pod",
        "pod-checkout-7f9c",
        "ImageTag",
        "tag-a1b2c3d",
        "RUNS_IMAGE",
        "kubernetes-1",
    )
    graph.upsert_edge(
        "Alert",
        "alert-1",
        "Pod",
        "pod-checkout-7f9c",
        "FIRED_ON",
        "kubernetes-1",
        {"join_key": "namespace+pod name"},
    )


def check_relate() -> dict[str, Any]:
    graph = SessionGraph()
    try:
        seed_demo_records(graph)
        release = graph.shortest_path("PullRequest", "pr-42", end_label="Pod")
        incident = graph.shortest_path("Alert", "alert-1", end_label="PullRequest")
        query_types = {
            "read": preflight_query_type(
                graph.db, "MATCH (n) RETURN n.key LIMIT 1"
            ),
            "write": preflight_query_type(
                graph.db, "CREATE (:Probe {key: $key})", {"key": "x"}
            ),
            "schema": preflight_query_type(
                graph.db, "CREATE INDEX probe_idx IF NOT EXISTS FOR (n:Probe) ON (n.key)"
            ),
        }
    finally:
        graph.close()

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "path_subgraph.rl"
        with SessionGraph(str(path)) as file_graph:
            seed_demo_records(file_graph)
        reopened = relate.connect(str(path))
        try:
            counts = reopened.execute(
                "MATCH (n) RETURN count(n) AS nodes"
            ).fetchall()
            edges = reopened.execute(
                "MATCH ()-[r]->() RETURN count(r) AS edges"
            ).fetchall()
        finally:
            reopened.close()
        file_info = {
            "exists": path.exists(),
            "bytes": path.stat().st_size if path.exists() else 0,
            "nodes": counts[0]["nodes"],
            "edges": edges[0]["edges"],
        }

    latency = benchmark_upserts()
    return {
        "release_path": release,
        "incident_path": incident,
        "query_types": query_types,
        "file_store": file_info,
        "latency": latency,
    }


async def check_proxy() -> dict[str, Any]:
    from fastmcp import Client

    recorder = CallRecorder(stub_config()["mcpServers"].keys())
    proxy = build_proxy(recorder=recorder)
    sessions: list[str] = []
    for _ in range(2):
        async with Client(proxy, mode="legacy") as client:
            tools = sorted(tool.name for tool in await client.list_tools())
            await client.call_tool("github_get_pull_request", {"number": 42})
            await client.call_tool("kubernetes_pods_list", {"namespace": "default"})
            sessions.append(recorder.calls[-1].session_id)
    first_session = sessions[0]
    return {
        "tools": tools,
        "calls": [
            {
                "exposed_name": call.exposed_name,
                "server": call.server,
                "tool": call.tool,
                "arguments": call.arguments,
                "result": call.result,
                "session_id": call.session_id,
            }
            for call in recorder.calls
        ],
        "session_count": len(recorder.session_ids()),
        "session_stable": all(
            call.session_id == first_session
            for call in recorder.calls_for(first_session)
        )
        and len(recorder.calls_for(first_session)) == 2,
    }


def query_types_ok(query_types: Mapping[str, str]) -> bool:
    return all(
        query_types.get(name) == expected
        for name, expected in REQUIRED_QUERY_TYPES.items()
    )


def gate_checks(
    *,
    release: PathResult,
    incident: PathResult,
    query_types: Mapping[str, str],
    latency: LatencyStats,
    file_store: Mapping[str, Any],
    proxy_result: Mapping[str, Any],
) -> dict[str, bool]:
    """The single definition of the spike's GO, shared by CLI and tests."""
    return {
        "release path found": release.found,
        "incident path found": incident.found,
        "plan-time query types": query_types_ok(query_types),
        "write latency within gate": latency_within_gate(latency),
        "file store round-trip counts": (
            file_store["exists"]
            and file_store["nodes"] == DEMO_NODE_COUNT
            and file_store["edges"] == DEMO_EDGE_COUNT
        ),
        "stable client session id": bool(proxy_result["session_stable"]),
    }


def run_checks() -> int:
    relate_result = check_relate()
    release = relate_result["release_path"]
    incident = relate_result["incident_path"]
    latency: LatencyStats = relate_result["latency"]
    file_info = relate_result["file_store"]

    print("Spike A, Relate")
    print(f"  release path  PR -> Pod:        {' -> '.join(release.node_keys)}")
    print(f"  incident path Alert -> PR:      {' -> '.join(incident.node_keys)}")
    print(f"  query_type before run:          {relate_result['query_types']}")
    print(
        "  single-file .rl:                "
        f"{file_info['nodes']} nodes, {file_info['edges']} edges, "
        f"{file_info['bytes']} bytes"
    )
    print(
        "  write latency per mapped call:  "
        f"median {latency.median_ms:.2f} ms, p95 {latency.p95_ms:.2f} ms, "
        f"max {latency.max_ms:.2f} ms over {latency.samples} calls"
    )
    print()
    print("Spike B, FastMCP proxy")
    proxy_result = asyncio.run(check_proxy())
    print(f"  tools:                          {', '.join(proxy_result['tools'])}")
    for call in proxy_result["calls"]:
        print(
            f"  {call['exposed_name']}: server={call['server']}, tool={call['tool']}, "
            f"args={call['arguments']}, result={call['result']}"
        )
    print(
        f"  stable session id:              {proxy_result['session_stable']} "
        f"({proxy_result['session_count']} sessions)"
    )
    print()
    print("Gate")
    checks = gate_checks(
        release=release,
        incident=incident,
        query_types=relate_result["query_types"],
        latency=latency,
        file_store=file_info,
        proxy_result=proxy_result,
    )
    for name, passed in checks.items():
        print(f"  {'PASS' if passed else 'FAIL'}  {name}")
    ok = all(checks.values())
    print("VERDICT:", "GO" if ok else "NO-GO")
    return 0 if ok else 1
