"""Section 1: the read-only ``graph_path`` tool."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from karto.config import build_runtime
from karto.graph import (
    PathEdge,
    ReadOnlyViolation,
    SessionGraph,
    read_only_rows,
)
from karto.graph_tools import (
    HARD_MAX_HOPS,
    GraphPathError,
    GraphPathTool,
    parse_node_ref,
    select_partial,
    type_distances,
)
from karto.mapper import Mapper

ROOT = Path(__file__).resolve().parents[1]
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
ALERT = "CheckoutHigh5xx/shop/checkout-7f9c"


def _release_calls():
    return [
        (
            "github_pull_request_read",
            {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
        ),
        ("github_list_commits", {"owner": "demo", "repo": "shop"}),
        ("kubernetes_pods_list", {}),
    ]


def _drive(tmp_path, calls, path_kwargs):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            for name, args in calls:
                await client.call_tool(name, args)
            result = await client.call_tool("graph_path", path_kwargs)
            return result.structured_content

    try:
        return runtime, asyncio.run(scenario())
    finally:
        runtime.close()


def test_found_path_keeps_stored_edge_direction_and_source_times(tmp_path):
    runtime, answer = _drive(
        tmp_path,
        _release_calls(),
        {"start": "PullRequest:42", "end_type": "Pod", "question": "live?"},
    )
    assert answer["found"]
    assert [n["type"] for n in answer["nodes"]] == [
        "PullRequest",
        "Commit",
        "ImageTag",
        "Pod",
    ]
    assert answer["summary"].startswith("linked")
    assert "cause" not in answer["summary"]

    by_type = {edge["type"]: edge for edge in answer["edges"]}
    # Stored direction is preserved even though traversal runs the other way.
    assert by_type["MERGED_VIA"]["from"]["type"] == "Commit"
    assert by_type["MERGED_VIA"]["to"]["type"] == "PullRequest"
    assert by_type["BUILT_FROM"]["from"]["type"] == "ImageTag"
    assert by_type["BUILT_FROM"]["to"]["type"] == "Commit"
    assert by_type["RUNS_IMAGE"]["from"]["type"] == "Pod"
    assert by_type["RUNS_IMAGE"]["to"]["type"] == "ImageTag"
    # Join hops carry the join key and value, and every hop cites its calls.
    assert by_type["BUILT_FROM"]["join_key"] == "ImageTag.tag -> Commit.sha"
    # Every hop also cites the rule that made it and how the values matched.
    assert by_type["RUNS_IMAGE"]["basis"] == "record"
    assert by_type["RUNS_IMAGE"]["match"] == "same-record"
    assert by_type["RUNS_IMAGE"]["rules"] == [
        "kubernetes/pods_list:Pod-[RUNS_IMAGE]->(ImageTag)"
    ]
    assert by_type["BUILT_FROM"]["basis"] == "join"
    assert by_type["BUILT_FROM"]["match"] == "normalised:strip_v_prefix+lowercase"
    assert by_type["BUILT_FROM"]["rules"] == ["ImageTag.tag -> Commit.sha"]
    assert by_type["MERGED_VIA"]["rules"] == [
        "Commit.repo+pr_number -> PullRequest.repo+number"
    ]
    for edge in answer["edges"]:
        assert edge["call_ids"]
        for call in edge["calls"]:
            assert call["server"] and call["tool"] and call["called_at"]
            assert call["mapping_rev"]

    # Source times come from the mapping, never from called_at.
    timed = {n["type"]: n for n in answer["time_order"]["nodes"]}
    assert timed["PullRequest"]["time_meaning"] == "merged_at"
    assert timed["Pod"]["time_meaning"] == "started_at"
    assert timed["Pod"]["time"] == "2026-11-15T10:03:00Z"


def test_not_found_hints_name_missing_records_and_only_reachable(tmp_path):
    runtime, answer = _drive(
        tmp_path,
        _release_calls()[:1],
        {"start": "PullRequest:42", "end_type": "Pod"},
    )
    assert not answer["found"]
    assert answer["nodes"] == [] and answer["edges"] == []
    hints = answer["hints"]
    assert len(hints) == 1
    assert "no Commit linked" in hints[0]["hint"]
    assert "not fetched in this session" in hints[0]["hint"]
    assert hints[0]["produced_by"] == "github"
    assert hints[0]["rule"] == "Commit.repo+pr_number -> PullRequest.repo+number"

    # After commits and pods, the other commits' dangling joins are not
    # reachable from PR #42, so only the checkout commit's own gaps show: the
    # ImageTag its pod image needs, and the ImageDigest its revision label
    # would resolve from the registry.
    runtime, answer = _drive(
        tmp_path,
        _release_calls()[:2],
        {"start": "PullRequest:42", "end_type": "Pod"},
    )
    assert not answer["found"]
    assert len(answer["hints"]) == 2
    assert "no ImageTag linked" in answer["hints"][0]["hint"]
    assert answer["hints"][0]["produced_by"] == "kubernetes"
    assert "no ImageDigest linked" in answer["hints"][1]["hint"]
    assert answer["hints"][1]["produced_by"] == "registry"


def test_incident_path_and_time_order_pairs(tmp_path):
    calls = _release_calls() + [
        (
            "grafana_alerting_rules_read",
            {"operation": "get", "rule_uid": "checkout-high-5xx"},
        )
    ]
    runtime, answer = _drive(
        tmp_path,
        calls,
        {"start": f"Alert:{ALERT}", "end_type": "PullRequest"},
    )
    assert answer["found"]
    assert [n["type"] for n in answer["nodes"]] == [
        "Alert",
        "Pod",
        "ImageTag",
        "Commit",
        "PullRequest",
    ]
    pairs = answer["time_order"]["pairs"]
    orders = {(p["from"]["type"], p["to"]["type"]): p["order"] for p in pairs}
    # The ImageTag has no source time, so its neighbouring pairs are unknown.
    assert orders[("Pod", "ImageTag")] == "unknown"
    assert orders[("ImageTag", "Commit")] == "unknown"
    # Commit and PullRequest share 10:01, so their pair is unknown too.
    assert orders[("Commit", "PullRequest")] == "unknown"


def _tool(graph):
    mapper = Mapper.from_directory(graph, ROOT / "mappings")
    return GraphPathTool(graph, mapper), mapper


def test_end_type_picks_nearest_with_stable_tie_break():
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "s")
        graph.upsert_node("Commit", "near")
        graph.upsert_node("Commit", "far")
        graph.upsert_node("ImageTag", "m")
        graph.upsert_edge("PullRequest", "s", "Commit", "near", "LINK", "c1")
        graph.upsert_edge("PullRequest", "s", "ImageTag", "m", "LINK", "c1")
        graph.upsert_edge("ImageTag", "m", "Commit", "far", "LINK", "c1")
        tool, _ = _tool(graph)
        answer = tool(start="PullRequest:s", end_type="Commit")
        assert answer["found"]
        assert answer["nodes"][-1]["key"] == "near"

        # Two targets at the same distance: the smaller key wins, stably.
        graph.upsert_node("Commit", "aaa")
        graph.upsert_edge("PullRequest", "s", "Commit", "aaa", "LINK", "c1")
        answer = tool(start="PullRequest:s", end_type="Commit")
        assert answer["nodes"][-1]["key"] in {"aaa", "near"}
        # Both are one hop; ORDER BY length, b.key picks "aaa".
        assert answer["nodes"][-1]["key"] == "aaa"


def test_time_order_before_after_unknown_from_source_times():
    with SessionGraph() as graph:
        graph.upsert_node(
            "PullRequest", "a", time="2026-01-01T10:00:00Z", time_meaning="merged_at"
        )
        graph.upsert_node("Commit", "b")  # no source time
        graph.upsert_node("Pod", "c", time="2026-01-01T10:05:00Z")
        graph.upsert_edge("PullRequest", "a", "Commit", "b", "LINK", "c1")
        graph.upsert_edge("Commit", "b", "Pod", "c", "LINK", "c1")
        tool, _ = _tool(graph)
        answer = tool(start="PullRequest:a", end="Pod:c")
        pairs = answer["time_order"]["pairs"]
        assert pairs[0]["order"] == "unknown"  # Commit has no time
        assert pairs[1]["order"] == "unknown"
        ordered = answer["time_order"]["nodes"]
        assert [n["key"] for n in ordered] == ["a", "c"]
        assert ordered[0]["time_meaning"] == "merged_at"

    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "a", time="2026-01-01T10:00:00Z")
        graph.upsert_node("Commit", "b", time="2026-01-01T10:05:00Z")
        graph.upsert_edge("PullRequest", "a", "Commit", "b", "LINK", "c1")
        tool, _ = _tool(graph)
        answer = tool(start="PullRequest:a", end="Commit:b")
        assert answer["time_order"]["pairs"][0]["order"] == "before"

    # Fix #9: a naive (timezone-less) timestamp is unknown, never a crash. The
    # old code raised TypeError comparing naive and aware datetimes.
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "a", time="2026-01-01T10:00:00")  # naive
        graph.upsert_node("Commit", "b", time="2026-01-01T10:05:00Z")  # aware
        graph.upsert_edge("PullRequest", "a", "Commit", "b", "LINK", "c1")
        tool, _ = _tool(graph)
        answer = tool(start="PullRequest:a", end="Commit:b")
        assert answer["found"]
        assert answer["time_order"]["pairs"][0]["order"] == "unknown"
        # The naive node is dropped from the ordered list, not crash-ordered.
        ordered = {n["key"] for n in answer["time_order"]["nodes"]}
        assert "a" not in ordered and "b" in ordered


def test_truncated_flag_is_carried_into_the_answer(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            result = await client.call_tool(
                "graph_path", {"start": "PullRequest:42", "end_type": "Pod"}
            )
            return result.structured_content

    try:
        answer = asyncio.run(scenario())
        assert answer["truncated"] is False
        runtime.mapper.truncated = True
        answer = runtime.graph_path(start="PullRequest:42", end_type="Pod")
        assert answer["truncated"] is True
    finally:
        runtime.close()


def test_memory_graph_timeout_is_enforced_and_bounds_work():
    # Fix #5 regression: on the in-memory store the old worker-thread timeout
    # never fired (relate is thread-affine and :memory: is per-connection), so a
    # slow query ran to completion. The cooperative deadline must return a
    # not-found answer promptly AND stop expanding nodes before the whole graph.
    with SessionGraph() as graph:
        # A 31-node binary tree in heap layout: parent of i is (i - 1) // 2.
        for i in range(31):
            graph.upsert_node("Pod", f"n{i}")
        for i in range(1, 31):
            graph.upsert_edge("Pod", f"n{(i - 1) // 2}", "Pod", f"n{i}", "LINK", "c1")
        tool, _ = _tool(graph)
        tool.query_timeout = 0.1
        original = tool._neighbors
        expanded = []

        def slow_neighbors(db, node):
            expanded.append(node)
            time.sleep(0.02)
            return original(db, node)

        tool._neighbors = slow_neighbors
        started = time.monotonic()
        answer = tool(start="Pod:n0", end_type="Alert")
        elapsed = time.monotonic() - started

    assert answer["found"] is False
    assert "timed out" in answer["error"]
    # Timely: far less than the 31 * 0.02 = 0.62s a full traversal would take.
    assert elapsed < 0.5
    # Bounded remaining work: the deadline stopped expansion well before all 31
    # nodes, rather than letting the query run to completion.
    assert 0 < len(expanded) < 31


def test_query_timeout_on_memory_returns_not_found_without_a_file_store():
    # The timeout path no longer needs a file store or a worker thread; a plain
    # in-memory graph with an overrunning query yields a not-found answer.
    with SessionGraph() as graph:
        graph.upsert_node("Commit", "a")
        graph.upsert_node("Pod", "b")
        graph.upsert_edge("Commit", "a", "Pod", "b", "LINK", "c1")
        tool, _ = _tool(graph)
        tool.query_timeout = 0.05
        original = tool._neighbors

        def slow(db, node):
            time.sleep(0.2)
            return original(db, node)

        tool._neighbors = slow
        answer = tool(start="Commit:a", end="Pod:b")
    assert answer["found"] is False
    assert "timed out" in answer["error"]


def test_writes_are_rejected_by_the_read_only_guard():
    with SessionGraph() as graph:
        with pytest.raises(ReadOnlyViolation):
            read_only_rows(graph.db, "CREATE (n:Thing {key: 'x'})")
        with pytest.raises(ReadOnlyViolation):
            read_only_rows(graph.db, "MATCH (n) DELETE n")
        # A genuine read passes.
        assert read_only_rows(graph.db, "MATCH (n) RETURN count(n) AS c") == [
            {"c": 0}
        ]


def test_parse_node_ref_accepts_both_forms_and_rejects_bad_input():
    assert parse_node_ref({"type": "Pod", "key": "k"}, "start") == ("Pod", "k")
    assert parse_node_ref("Pod:k", "start") == ("Pod", "k")
    for bad in ("Pod", {"type": "Pod"}, 42, "", "nokey"):
        with pytest.raises(GraphPathError):
            parse_node_ref(bad, "start")


def test_max_hops_is_clamped_and_validated():
    with SessionGraph() as graph:
        graph.upsert_node("Commit", "a")
        graph.upsert_node("Pod", "b")
        graph.upsert_edge("Commit", "a", "Pod", "b", "LINK", "c1")
        tool, _ = _tool(graph)
        with pytest.raises(GraphPathError):
            tool(start="Commit:a", end_type="Pod", max_hops=0)
        with pytest.raises(GraphPathError):
            tool(start="Commit:a")  # neither end nor end_type
        with pytest.raises(GraphPathError):
            tool(start="Commit:a", end="Pod:b", end_type="Pod")  # both
        # A large max_hops is clamped, not rejected.
        answer = tool(start="Commit:a", end_type="Pod", max_hops=HARD_MAX_HOPS + 5)
        assert answer["found"]


# -- Re-review round 2: type validation at the query trust boundary ----------


def test_label_expression_types_are_rejected_before_any_query():
    # Codex probe: start={"type":"A`|`B","key":"a"} was interpolated into
    # Cypher as a label alternative and returned found=true with an invented
    # node type. The checked name syntax must reject it before any query.
    with SessionGraph() as graph:
        graph.upsert_node("Commit", "a")
        graph.upsert_node("Pod", "b")
        graph.upsert_edge("Commit", "a", "Pod", "b", "LINK", "c1")
        tool, _ = _tool(graph)
        injected = "Commit`|`Pod"
        for kwargs in (
            {"start": {"type": injected, "key": "a"}, "end": "Pod:b"},
            {"start": "Commit:a", "end": {"type": injected, "key": "b"}},
            {"start": "Commit:a", "end_type": injected},
        ):
            with pytest.raises(GraphPathError) as excinfo:
                tool(**kwargs)
            # The error never echoes the injected expression.
            assert injected not in str(excinfo.value)
        # The legitimate query over the same graph still works.
        assert tool(start="Commit:a", end="Pod:b")["found"]


def test_types_outside_the_mapping_files_are_rejected():
    with SessionGraph() as graph:
        graph.upsert_node("Rogue", "x")
        graph.upsert_node("Pod", "p")
        tool, _ = _tool(graph)
        with pytest.raises(GraphPathError, match="mapping files"):
            tool(start="Rogue:x", end_type="Pod")
        with pytest.raises(GraphPathError, match="mapping files"):
            tool(start="Pod:p", end_type="Rogue")


def test_credential_end_type_is_rejected_and_never_persisted(tmp_path):
    # Codex probe: end_type='ghp_...' succeeded as a normal no-path request
    # and persisted the whole credential under end.type in answers.jsonl.
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    token = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"

    async def scenario():
        async with Client(runtime.proxy) as client:
            with pytest.raises(ToolError) as excinfo:
                await client.call_tool(
                    "graph_path", {"start": "Pod:absent", "end_type": token}
                )
            assert token not in str(excinfo.value)

    try:
        with pytest.raises(GraphPathError) as excinfo:
            runtime.graph_path(start="Pod:absent", end_type=token)
        assert token not in str(excinfo.value)
        asyncio.run(scenario())
        answers = runtime.ledger.directory / "answers.jsonl"
        text = answers.read_text() if answers.exists() else ""
        assert token not in text
    finally:
        runtime.close()


# -- Re-review round 2: the deadline covers the final query phases -----------


def test_overdue_final_edge_enrichment_returns_timeout():
    # Codex probe: with a 0.01s timeout, delaying only the final _edge lookup
    # by 0.1s used to return found=true with no error. A late answer must be a
    # timeout, never a success.
    with SessionGraph() as graph:
        graph.upsert_node("Commit", "a")
        graph.upsert_node("Pod", "b")
        graph.upsert_edge("Commit", "a", "Pod", "b", "LINK", "c1")
        tool, _ = _tool(graph)
        tool.query_timeout = 0.01
        original = tool._edge

        def slow_edge(*args, **kwargs):
            time.sleep(0.1)
            return original(*args, **kwargs)

        tool._edge = slow_edge
        answer = tool(start="Commit:a", end="Pod:b")
    assert answer["found"] is False
    assert "timed out" in answer["error"]
    assert answer["nodes"] == [] and answer["edges"] == []


def test_overdue_hint_traversal_returns_timeout():
    # Codex probe: delaying only _hints by 0.1s against a 0.01s timeout used
    # to return an ordinary no-path answer with no timeout error.
    with SessionGraph() as graph:
        graph.upsert_node("Commit", "a")
        graph.upsert_node("Pod", "b")
        graph.upsert_edge("Commit", "a", "Pod", "b", "LINK", "c1")
        tool, _ = _tool(graph)
        tool.query_timeout = 0.01
        original = tool._hints

        def slow_hints(*args, **kwargs):
            time.sleep(0.1)
            return original(*args, **kwargs)

        tool._hints = slow_hints
        answer = tool(start="Commit:a", end_type="Alert")
    assert answer["found"] is False
    assert "timed out" in answer["error"]
    assert answer["hints"] == []

# -- partial answers: the reachable part of the route ----------------------

JOIN_PAIRS = [
    ("Commit", "PullRequest"),
    ("Alert", "Pod"),
    ("Event", "Pod"),
    ("ImageTag", "Commit"),
    ("Freight", "ImageTag"),
    ("Stage", "Freight"),
    ("Application", "Pod"),
    ("Stage", "Application"),
    ("Flow", "Pod"),
]


def _edge(a, b, type="LINK"):
    return PathEdge(type, a[0], a[1], b[0], b[1])


def _adjacency(*pairs):
    """An undirected adjacency map from (a, b) node pairs (a -> b stored)."""
    adjacency: dict = {}
    for a, b in pairs:
        edge = _edge(a, b)
        adjacency.setdefault(a, []).append((b, edge))
        adjacency.setdefault(b, []).append((a, edge))
    return adjacency


def test_type_distances_follow_the_join_rules():
    distances = type_distances(JOIN_PAIRS, "Commit")
    assert distances == {
        "Commit": 0,
        "PullRequest": 1,
        "ImageTag": 1,
        "Freight": 2,
        "Stage": 3,
        "Application": 4,
        "Pod": 5,
        "Alert": 6,
        "Event": 6,
        "Flow": 6,
    }
    assert "ToolCall" not in type_distances(JOIN_PAIRS, "Pod")


def test_partial_selection_longest_then_closest_then_stable():
    start = ("Pod", "shop/payments-9a1b")
    image = ("ImageTag", "img")
    event = ("Event", "ev")
    other = ("Pod", "shop/other")
    app = ("Application", "app")
    stage = ("Stage", "st")
    distances = type_distances(JOIN_PAIRS, "Commit")

    # The longest chain toward the target wins, even over a chain that ends
    # closer: Pod -> Application -> Stage beats Pod -> ImageTag.
    nodes, edges = select_partial(
        _adjacency((start, image), (start, app), (app, stage)),
        start,
        "Commit",
        distances,
        6,
    )
    assert nodes == [start, app, stage] and len(edges) == 2

    # A detour away from the target is not a chain toward it, however long:
    # Pod -> Event(checkout) -> Pod(checkout) -> ImageTag loses to Pod -> ImageTag.
    checkout_image = ("ImageTag", "checkout")
    nodes, _ = select_partial(
        _adjacency((start, image), (start, event), (event, other), (other, checkout_image)),
        start,
        "Commit",
        distances,
        6,
    )
    assert nodes == [start, image]

    # Same length: the last node closest to the target type wins.
    freight = ("Freight", "f")
    nodes, _ = select_partial(
        _adjacency((start, app), (app, freight), (app, stage)),
        start,
        "Commit",
        distances,
        6,
    )
    assert nodes == [start, app, freight]

    # Same length and distance: the lexicographically smallest chain wins,
    # in either fetch order.
    for first, second in ((("ImageTag", "a"), ("ImageTag", "b")), (("ImageTag", "b"), ("ImageTag", "a"))):
        nodes, _ = select_partial(
            _adjacency((start, first), (start, second)),
            start,
            "Commit",
            distances,
            6,
        )
        assert nodes == [start, ("ImageTag", "a")]

    # Parallel edges on one node route: the stable edge order picks the
    # smallest stored edge identity, in either fetch order.
    edge_by_type = {
        "A_LINK": _edge(start, image, "A_LINK"),
        "B_LINK": _edge(start, image, "B_LINK"),
    }
    for order in (("A_LINK", "B_LINK"), ("B_LINK", "A_LINK")):
        parallel = [edge_by_type[edge_type] for edge_type in order]
        adjacency = {
            start: [(image, edge) for edge in parallel],
            image: [(start, edge) for edge in parallel],
        }
        nodes, edges = select_partial(adjacency, start, "Commit", distances, 6)
        assert nodes == [start, image]
        assert [edge.type for edge in edges] == ["A_LINK"]

    # max_hops bounds the route like it bounds the found search.
    nodes, _ = select_partial(
        _adjacency((start, app), (app, stage)), start, "Commit", distances, 1
    )
    assert nodes == [start, app]

    # With nothing fetched but the start, the start itself is the chain.
    nodes, edges = select_partial({start: []}, start, "Commit", distances, 6)
    assert nodes == [start] and edges == []


def test_partial_chain_names_the_first_missing_record(tmp_path):
    runtime, answer = _drive(
        tmp_path,
        [("kubernetes_pods_list", {})],
        {"start": "Pod:shop/payments-9a1b", "end_type": "Commit"},
    )
    assert not answer["found"]
    partial = answer["partial"]
    assert [(n["type"], n["key"]) for n in partial["nodes"]] == [
        ("Pod", "shop/payments-9a1b"),
        ("ImageTag", "ghcr.io/demo/shop-payments:40c4770202821f32b6da336e22f1dfb6263e542f"),
    ]
    # Receipts (source calls), source-time order and a Mermaid diagram.
    assert partial["edges"][0]["calls"]
    assert partial["edges"][0]["calls"][0]["tool"] == "pods_list"
    assert partial["time_order"]["pairs"][0]["from"]["type"] == "Pod"
    assert partial["mermaid"].startswith("flowchart LR")
    # The first missing record at the chain's end: the missing Commit.
    assert partial["missing"]["hint"] == "Commit 40c4770\u2026 not fetched; github produces it"
    assert partial["missing"]["record"] == "Commit 40c4770\u2026"
    assert partial["missing"]["produced_by"] == "github"
    assert partial["summary"].startswith("partial: Pod shop/payments-9a1b -> ImageTag")
    assert "stops at Commit 40c4770\u2026" in partial["summary"]
    # The top level stays a plain no-path answer.
    assert answer["nodes"] == [] and answer["edges"] == []
    assert answer["summary"] == partial["summary"]


def test_partial_names_the_asked_for_record_when_nothing_joins_to_it():
    with SessionGraph() as graph:
        graph.upsert_node("Pod", "shop/one")
        tool, _ = _tool(graph)
        answer = tool(
            start="Pod:shop/one",
            end="Commit:1c1c15b53360a54ddf089e56e7153f1ad769fa10",
        )
    assert not answer["found"]
    missing = answer["partial"]["missing"]
    assert missing["hint"] == "no Commit with this SHA in the fetched data"
    assert missing["record"] == "Commit 1c1c15b\u2026"
    assert answer["partial"]["nodes"] == [
        {"type": "Pod", "key": "shop/one", "props": {}}
    ]


def test_partial_ignores_a_longer_detour_away_from_the_target():
    with SessionGraph() as graph:
        graph.upsert_node("Pod", "shop/payments-9a1b")
        graph.upsert_node("ImageTag", "40c4770202821f32b6da336e22f1dfb6263e542f")
        graph.upsert_node("Event", "shop/checkout-7f9c/BackOff")
        graph.upsert_node("Pod", "shop/checkout-7f9c")
        graph.upsert_node("ImageTag", "1c1c15b53360a54ddf089e56e7153f1ad769fa10")
        graph.upsert_edge(
            "Pod", "shop/payments-9a1b", "ImageTag",
            "40c4770202821f32b6da336e22f1dfb6263e542f", "RUNS_IMAGE", "c1",
        )
        # The detour is genuinely reachable from the payments pod, and longer
        # than its image chain: payments -> event -> checkout pod -> its image.
        graph.upsert_edge(
            "Event", "shop/checkout-7f9c/BackOff", "Pod", "shop/payments-9a1b",
            "EVENT_ON", "c1",
        )
        graph.upsert_edge(
            "Event", "shop/checkout-7f9c/BackOff", "Pod", "shop/checkout-7f9c",
            "EVENT_ON", "c1",
        )
        graph.upsert_edge(
            "Pod", "shop/checkout-7f9c", "ImageTag",
            "1c1c15b53360a54ddf089e56e7153f1ad769fa10", "RUNS_IMAGE", "c1",
        )
        tool, _ = _tool(graph)
        answer = tool(start="Pod:shop/payments-9a1b", end_type="Commit")
    assert not answer["found"]
    # The reachable detour is longer but runs away from the target type.
    assert [n["key"] for n in answer["partial"]["nodes"]] == [
        "shop/payments-9a1b",
        "40c4770202821f32b6da336e22f1dfb6263e542f",
    ]
    assert answer["partial"]["missing"]["hint"] == "Commit not fetched; github produces it"


def test_partial_finds_the_longest_route_when_shorter_routes_converge():
    # Codex review blocker 1: BFS's single-parent tree dropped the longest
    # route toward the target when shorter routes converge on its nodes.
    with SessionGraph() as graph:
        graph.upsert_node("Pod", "p")
        graph.upsert_node("ImageTag", "i")
        graph.upsert_node("Application", "a")
        graph.upsert_node("Stage", "s")
        graph.upsert_node("Freight", "f")
        graph.upsert_edge("Pod", "p", "ImageTag", "i", "RUNS_IMAGE", "c1")
        graph.upsert_edge("Application", "a", "Pod", "p", "DEPLOYS", "c1")
        graph.upsert_edge("Stage", "s", "Application", "a", "USES", "c1")
        graph.upsert_edge("Stage", "s", "Freight", "f", "HAS_FREIGHT", "c1")
        graph.upsert_edge("Freight", "f", "ImageTag", "i", "CONTAINS", "c1")
        tool, _ = _tool(graph)
        answer = tool(start="Pod:p", end_type="Commit")
    assert not answer["found"]
    # Every step is strictly closer to the target type: 5, 4, 3, 2, 1.
    assert [(n["type"], n["key"]) for n in answer["partial"]["nodes"]] == [
        ("Pod", "p"),
        ("Application", "a"),
        ("Stage", "s"),
        ("Freight", "f"),
        ("ImageTag", "i"),
    ]


def test_partial_ties_are_identical_regardless_of_fetch_order():
    # Codex review blocker 2: the tie between Pod p -> Application a -> Stage s
    # and Pod p -> Application z -> Stage s must not depend on insertion order.
    def chain_of(order):
        with SessionGraph() as graph:
            graph.upsert_node("Pod", "p")
            for app in order:
                graph.upsert_node("Application", app)
                graph.upsert_edge("Application", app, "Pod", "p", "DEPLOYS", "c1")
            graph.upsert_node("Stage", "s")
            for app in order:
                graph.upsert_edge("Stage", "s", "Application", app, "USES", "c1")
            tool, _ = _tool(graph)
            answer = tool(start="Pod:p", end_type="Commit")
        return [(n["type"], n["key"]) for n in answer["partial"]["nodes"]]

    expected = [("Pod", "p"), ("Application", "a"), ("Stage", "s")]
    assert chain_of(["z", "a"]) == expected
    assert chain_of(["a", "z"]) == expected


def test_no_partial_when_the_start_record_is_not_in_the_graph(tmp_path):
    _, answer = _drive(tmp_path, [], {"start": "Pod:shop/nope", "end_type": "Commit"})
    assert not answer["found"]
    assert "partial" not in answer
    assert answer["hints"]


# -- equal-hop tie-break: running-image lineage over config lineage --------


def _seed_drill_tie(graph, *, config_first: bool = True):
    """Reproduce the OOMKill drill graph where both Pod->Application->Commit->PR
    (alterminder/homelab#311) and Pod->ImageTag->Commit->PR
    (alterminder/mcgp-demo#5) are 3 hops from the Pod."""
    pod = "mcgp-demo/checkout-c5d468fff-6r27l"
    app_sha = "5d72f4f5d56731458b37b859ba19e1bfcaa5ba95"
    cfg_sha = "f657d68eb49014982a8dc3fe7b852256bf6a1f66"
    app_commit = f"alterminder/mcgp-demo@{app_sha}"
    cfg_commit = f"alterminder/homelab@{cfg_sha}"
    app_pr = "alterminder/mcgp-demo#5"
    cfg_pr = "alterminder/homelab#311"

    graph.upsert_node("Pod", pod, namespace="mcgp-demo", name="checkout-c5d468fff-6r27l")

    def add_config():
        graph.upsert_node("Application", "argocd/mcgp-demo")
        graph.upsert_node("Commit", cfg_commit, repo="alterminder/homelab", sha=cfg_sha)
        graph.upsert_node("PullRequest", cfg_pr, repo="alterminder/homelab", number=311)
        graph.upsert_edge("Application", "argocd/mcgp-demo", "Pod", pod, "DEPLOYS", "c-app")
        graph.upsert_edge("Application", "argocd/mcgp-demo", "Commit", cfg_commit, "SYNCED_FROM", "c-sync")
        graph.upsert_edge("Commit", cfg_commit, "PullRequest", cfg_pr, "MERGED_VIA", "c-cfg-pr")

    def add_image():
        graph.upsert_node("ImageTag", app_sha, tag=app_sha, repository="mcgp-demo/checkout")
        graph.upsert_node("Commit", app_commit, repo="alterminder/mcgp-demo", sha=app_sha)
        graph.upsert_node("PullRequest", app_pr, repo="alterminder/mcgp-demo", number=5)
        graph.upsert_edge("Pod", pod, "ImageTag", app_sha, "RUNS_IMAGE", "c-pod")
        graph.upsert_edge("ImageTag", app_sha, "Commit", app_commit, "BUILT_FROM", "c-img")
        graph.upsert_edge("Commit", app_commit, "PullRequest", app_pr, "MERGED_VIA", "c-app-pr")

    if config_first:
        add_config()
        add_image()
    else:
        add_image()
        add_config()
    return pod, app_commit, cfg_commit, app_pr, cfg_pr


@pytest.mark.parametrize("config_first", [True, False])
def test_equal_hop_tie_prefers_running_image_over_config_lineage(config_first):
    """Regression: with equal 3-hop paths to alterminder/homelab#311 (config)
    and alterminder/mcgp-demo#5 (running image), prefer the running image path
    and expose the tied config end key in alternatives."""
    with SessionGraph() as graph:
        pod, app_commit, cfg_commit, app_pr, cfg_pr = _seed_drill_tie(
            graph, config_first=config_first
        )
        tool, _ = _tool(graph)

        # Pod -> PullRequest (3 hops each; lexicographically homelab < mcgp-demo).
        pr_answer = tool(start=f"Pod:{pod}", end_type="PullRequest")
        assert pr_answer["found"]
        assert [n["type"] for n in pr_answer["nodes"]] == [
            "Pod", "ImageTag", "Commit", "PullRequest",
        ]
        assert pr_answer["nodes"][-1]["key"] == app_pr
        assert pr_answer["alternatives"] == [cfg_pr]

        # Pod -> Commit (2 hops each) obeys the same rule.
        commit_answer = tool(start=f"Pod:{pod}", end_type="Commit")
        assert commit_answer["found"]
        assert [n["type"] for n in commit_answer["nodes"]] == [
            "Pod", "ImageTag", "Commit",
        ]
        assert commit_answer["nodes"][-1]["key"] == app_commit
        assert commit_answer["alternatives"] == [cfg_commit]

        # Pinning the alternative end key directly returns it with no alternatives.
        pinned = tool(start=f"Pod:{pod}", end=f"PullRequest:{cfg_pr}")
        assert pinned["found"]
        assert [n["type"] for n in pinned["nodes"]] == [
            "Pod", "Application", "Commit", "PullRequest",
        ]
        assert pinned["nodes"][-1]["key"] == cfg_pr
        assert pinned["alternatives"] == []

        # SessionGraph.shortest_path uses the exact same tie-break rule.
        direct = graph.shortest_path("Pod", pod, end_label="PullRequest")
        assert direct.found
        assert direct.node_labels == ["Pod", "ImageTag", "Commit", "PullRequest"]
        assert direct.node_keys[-1] == app_pr
        assert direct.alternatives == [cfg_pr]


def test_equal_hop_neutral_tie_lists_alternatives():
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "s")
        graph.upsert_node("Commit", "near")
        graph.upsert_node("Commit", "aaa")
        graph.upsert_edge("PullRequest", "s", "Commit", "near", "LINK", "c1")
        graph.upsert_edge("PullRequest", "s", "Commit", "aaa", "LINK", "c1")
        tool, _ = _tool(graph)
        answer = tool(start="PullRequest:s", end_type="Commit")
        assert answer["found"]
        assert answer["nodes"][-1]["key"] == "aaa"
        assert answer["alternatives"] == ["near"]


def test_graph_path_tool_description_mentions_tie_break_and_alternatives(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def describe():
        async with Client(runtime.proxy) as client:
            tools = await client.list_tools()
            return next(t.description for t in tools if t.name == "graph_path")

    try:
        desc = asyncio.run(describe())
    finally:
        runtime.close()
    assert "alternatives" in desc
    assert "ImageTag" in desc or "running image" in desc


def test_equal_hop_tie_from_alert_and_ledger_records_alternatives(tmp_path):
    """Alert -> Pod -> ImageTag -> Commit -> PR beats Alert -> Pod ->
    Application -> Commit -> PR at 4 hops, and the ledger records alternatives."""
    import json
    from karto.ledger import EvidenceLedger

    with SessionGraph() as graph:
        pod, _, _, app_pr, cfg_pr = _seed_drill_tie(graph, config_first=True)
        alert = "CheckoutOOM/mcgp-demo/checkout-c5d468fff-6r27l"
        graph.upsert_node("Alert", alert)
        graph.upsert_edge("Alert", alert, "Pod", pod, "FIRED_ON", "c-alert")
        mapper = Mapper.from_directory(graph, ROOT / "mappings")
        ledger = EvidenceLedger(tmp_path, "run-tie")
        tool = GraphPathTool(graph, mapper, ledger)

        answer = tool(start=f"Alert:{alert}", end_type="PullRequest")
        assert answer["found"]
        assert [n["type"] for n in answer["nodes"]] == [
            "Alert", "Pod", "ImageTag", "Commit", "PullRequest",
        ]
        assert answer["nodes"][-1]["key"] == app_pr
        assert answer["alternatives"] == [cfg_pr]

        pinned = tool(start=f"Alert:{alert}", end=f"PullRequest:{cfg_pr}")
        assert pinned["found"]
        assert pinned["alternatives"] == []

        records = [
            json.loads(line)
            for line in (ledger.directory / "answers.jsonl").read_text().splitlines()
        ]
        assert records[0]["alternatives"] == [cfg_pr]
        assert "alternatives" not in records[1]


@pytest.mark.parametrize("config_first", [True, False])
@pytest.mark.parametrize("deploys_incoming", [False, True])
@pytest.mark.parametrize("with_alternative", [False, True])
def test_shared_endpoint_prefers_image_path_in_both_session_graph_and_tool(
    config_first, deploys_incoming, with_alternative
):
    with SessionGraph() as graph:
        graph.upsert_node("Pod", "s")
        graph.upsert_node("Commit", "common")
        graph.upsert_node("PullRequest", "z-app")
        graph.upsert_edge("Commit", "common", "PullRequest", "z-app", "MERGED_VIA", "c3")

        def add_config():
            graph.upsert_node("Application", "cfg")
            if deploys_incoming:
                graph.upsert_edge("Application", "cfg", "Pod", "s", "DEPLOYS", "c1")
            else:
                graph.upsert_edge("Pod", "s", "Application", "cfg", "DEPLOYS", "c1")
            graph.upsert_edge("Application", "cfg", "Commit", "common", "SYNCED_FROM", "c2")
            if with_alternative:
                graph.upsert_node("Commit", "cfg-only")
                graph.upsert_node("PullRequest", "a-config")
                graph.upsert_edge("Application", "cfg", "Commit", "cfg-only", "SYNCED_FROM", "c4")
                graph.upsert_edge("Commit", "cfg-only", "PullRequest", "a-config", "MERGED_VIA", "c5")

        def add_image():
            graph.upsert_node("ImageTag", "image")
            graph.upsert_edge("Pod", "s", "ImageTag", "image", "RUNS_IMAGE", "c6")
            graph.upsert_edge("ImageTag", "image", "Commit", "common", "BUILT_FROM", "c7")

        branches = [add_config, add_image] if config_first else [add_image, add_config]
        for add_branch in branches:
            add_branch()

        tool, _ = _tool(graph)
        direct = graph.shortest_path("Pod", "s", end_label="PullRequest")
        via_tool = tool(start="Pod:s", end_type="PullRequest")
        expected_nodes = [
            ("Pod", "s"), ("ImageTag", "image"),
            ("Commit", "common"), ("PullRequest", "z-app"),
        ]
        alternatives = ["a-config"] if with_alternative else []
        assert list(zip(direct.node_labels, direct.node_keys)) == expected_nodes
        assert direct.alternatives == alternatives
        assert [(n["type"], n["key"]) for n in via_tool["nodes"]] == expected_nodes
        assert via_tool["alternatives"] == alternatives
        pinned = graph.shortest_path("Pod", "s", end_label="PullRequest", end_key="z-app")
        assert list(zip(pinned.node_labels, pinned.node_keys)) == expected_nodes
        assert pinned.alternatives == []


# -- drill gap #7: Pod-anchored paths keep joined Events; ImageTag source time --


def _fixture(relative: str) -> dict:
    import json

    return json.loads((ROOT / "fixtures" / relative).read_text())


def test_pod_anchored_path_attaches_joined_events_with_receipts(tmp_path):
    """Drill gap #7 (19 Nov OOMKill drill): a Pod-anchored path dropped the
    Kubernetes Event explaining the OOMKill, because the Event sits beside the
    Pod (EVENT_ON) rather than on the shortest route to the image. The joined
    Events must ride along under ``events`` with their stored receipts and freeze
    into the ledger path file — no invented link."""
    import json

    import relate

    from karto.ledger import EvidenceLedger
    from karto.mapper import parse_payload

    with SessionGraph() as graph:
        mapper = Mapper.from_directory(graph, ROOT / "mappings")
        mapper.map_call(
            "kubernetes", "pods_list",
            parse_payload(_fixture("kubernetes/pods_list.json")["content"][0]["text"]),
            call_id="pods", called_at="2026-11-15T10:20:00Z",
        )
        mapper.map_call(
            "kubernetes", "events_list",
            parse_payload(_fixture("kubernetes/events_list.json")["content"][0]["text"]),
            call_id="events", called_at="2026-11-15T10:20:01Z",
        )
        ledger = EvidenceLedger(tmp_path, "run-events")
        tool = GraphPathTool(graph, mapper, ledger)
        answer = tool(start="Pod:shop/payments-9a1b", end_type="ImageTag")

    assert answer["found"]
    assert [n["type"] for n in answer["nodes"]] == ["Pod", "ImageTag"]
    # Both Warning Events joined to the Pod ride along, each on its stored
    # EVENT_ON edge citing the events_list call (the receipt, not a new link).
    events = answer["events"]
    by_reason = {event["node"]["props"]["reason"]: event for event in events}
    assert set(by_reason) == {"OOMKilling", "BackOff"}
    for event in events:
        assert event["node"]["type"] == "Event"
        assert event["edge"]["type"] == "EVENT_ON"
        assert event["edge"]["from"]["type"] == "Event"
        assert event["edge"]["to"] == {"type": "Pod", "key": "shop/payments-9a1b"}
        assert event["edge"]["call_ids"] == ["events"]
        assert event["edge"]["calls"][0]["tool"] == "events_list"
    # The Event that explains the OOMKill keeps its own source time.
    assert by_reason["OOMKilling"]["node"]["time"] == "2026-11-15T10:06:00Z"
    assert by_reason["OOMKilling"]["node"]["time_meaning"] == "event_time"
    # The diagram shows the attached Events beside the Pod.
    assert "OOMKilling" in answer["mermaid"]

    # The ledger records the Events and freezes them into the path file.
    record = json.loads(
        (ledger.directory / "answers.jsonl").read_text().splitlines()[0]
    )
    assert {e["node"]["key"] for e in record["events"]} == {
        e["node"]["key"] for e in events
    }
    for event in record["events"]:
        assert event["edge"]["edge_type"] == "EVENT_ON"
        assert event["edge"]["calls"]
    db = relate.connect(
        str(ledger.directory / record["path_subgraph_file"]), read_only=True
    )
    try:
        labels = {
            row["label"]: row["n"]
            for row in db.execute(
                "MATCH (n) RETURN labels(n)[0] AS label, count(n) AS n"
            ).fetchall()
        }
        assert labels["Event"] == 2
        assert labels["Pod"] == 1 and labels["ImageTag"] == 1
        edge_types = {
            row["type"]
            for row in db.execute(
                "MATCH ()-[r]->() RETURN type(r) AS type"
            ).fetchall()
        }
        assert "EVENT_ON" in edge_types
    finally:
        db.close()


def test_borrowed_image_tag_time_freezes_with_its_digest_evidence(tmp_path):
    """PR #85 review P2: the ImageTag time is borrowed from the ImageDigest it
    resolved to on the path. The derivation must freeze with its supporting
    evidence — the digest node, the RESOLVES_TO edge and the registry receipt —
    so the frozen path still shows where the time came from after the in-memory
    session ends, and verify-evidence still passes."""
    import json

    import relate

    from karto.handoff import verify_evidence
    from karto.ledger import EvidenceLedger
    from karto.mapper import parse_payload

    with SessionGraph() as graph:
        mapper = Mapper.from_directory(graph, ROOT / "mappings")
        mapper.map_call(
            "kubernetes", "pods_list",
            parse_payload(_fixture("kubernetes/pods_list.json")["content"][0]["text"]),
            call_id="pods", called_at="2026-11-15T10:20:00Z",
        )
        mapper.map_call(
            "github", "list_commits",
            parse_payload(_fixture("github/list_commits.json")["content"][0]["text"]),
            call_id="commits", called_at="2026-11-15T10:21:02Z",
            args={"owner": "demo", "repo": "shop"},
        )
        mapper.map_call(
            "registry", "get_image_info",
            _fixture("registry/get_image_info.json")["structuredContent"],
            call_id="info", called_at="2026-11-15T10:21:01Z",
        )
        ledger = EvidenceLedger(tmp_path, "run-image-time")
        tool = GraphPathTool(graph, mapper, ledger)
        answer = tool(start="Pod:shop/checkout-7f9c", end_type="ImageDigest")

    assert answer["found"]
    assert [n["type"] for n in answer["nodes"]] == ["Pod", "ImageTag", "ImageDigest"]
    image = answer["nodes"][1]
    # Borrowed from the on-path digest's created time, not the 10:21 registry call.
    assert image["time"] == "2026-11-15T10:02:00Z"
    assert image["time_meaning"] == "created_at"
    orders = {
        (p["from"]["type"], p["to"]["type"]): p["order"]
        for p in answer["time_order"]["pairs"]
    }
    assert orders[("Pod", "ImageTag")] == "after"

    record = json.loads(
        (ledger.directory / "answers.jsonl").read_text().splitlines()[0]
    )
    assert verify_evidence(ledger.directory / "answers.jsonl") == 0
    db = relate.connect(
        str(ledger.directory / record["path_subgraph_file"]), read_only=True
    )
    try:
        # The frozen ImageTag carries the derived time...
        tag_props = db.execute(
            "MATCH (n:ImageTag) RETURN properties(n) AS p"
        ).fetchall()[0]["p"]
        assert tag_props["time"] == "2026-11-15T10:02:00Z"
        assert tag_props["time_meaning"] == "created_at"
        # ...supported by the digest node and its own source time.
        labels = {
            row["label"]: row["n"]
            for row in db.execute(
                "MATCH (n) RETURN labels(n)[0] AS label, count(n) AS n"
            ).fetchall()
        }
        assert labels["ImageDigest"] == 1
        digest_props = db.execute(
            "MATCH (n:ImageDigest) RETURN properties(n) AS p"
        ).fetchall()[0]["p"]
        assert digest_props["time"] == "2026-11-15T10:02:00Z"
        # The resolution edge and the registry receipt freeze with the path.
        edge_types = {
            row["type"]
            for row in db.execute(
                "MATCH ()-[r]->() RETURN type(r) AS type"
            ).fetchall()
        }
        assert "RESOLVES_TO" in edge_types
        call_ids = {
            row["key"]
            for row in db.execute("MATCH (t:ToolCall) RETURN t.key AS key").fetchall()
        }
        assert "info" in call_ids
        resolves_calls = db.execute(
            "MATCH ()-[r:RESOLVES_TO]->() RETURN r.call_ids AS c"
        ).fetchall()[0]["c"]
        assert "info" in resolves_calls
    finally:
        db.close()


def test_image_tag_time_comes_only_from_the_paths_resolved_digest():
    """PR #85 review P2: with two recorded RESOLVES_TO joins for the same tag,
    the borrowed time must come from the digest this path actually resolved to,
    not a hash-sorted other observation; with no digest on the path the ImageTag
    time stays unknown."""
    from karto.mapper import parse_payload

    info = _fixture("registry/get_image_info.json")["structuredContent"]
    other = dict(info, digest="sha256:" + "0" * 64, created="2026-11-16T10:02:00Z")

    with SessionGraph() as graph:
        mapper = Mapper.from_directory(graph, ROOT / "mappings")
        mapper.map_call(
            "kubernetes", "pods_list",
            parse_payload(_fixture("kubernetes/pods_list.json")["content"][0]["text"]),
            call_id="pods", called_at="2026-11-15T10:20:00Z",
        )
        mapper.map_call(
            "github", "list_commits",
            parse_payload(_fixture("github/list_commits.json")["content"][0]["text"]),
            call_id="commits", called_at="2026-11-15T10:21:02Z",
            args={"owner": "demo", "repo": "shop"},
        )
        mapper.map_call(
            "registry", "get_image_info", info,
            call_id="info", called_at="2026-11-15T10:21:01Z",
        )
        mapper.map_call(
            "registry", "get_image_info", other,
            call_id="info-other", called_at="2026-11-16T10:21:01Z",
        )
        tool = GraphPathTool(graph, mapper)
        # Both resolutions are recorded; pin the original digest on the path.
        answer = tool(start="Pod:shop/checkout-7f9c", end=f"ImageDigest:{info['digest']}")
        assert answer["found"]
        assert [n["type"] for n in answer["nodes"]] == ["Pod", "ImageTag", "ImageDigest"]
        assert answer["nodes"][-1]["key"] == info["digest"]
        # The tag borrows THIS digest's created time, not the other observation's.
        assert answer["nodes"][1]["time"] == "2026-11-15T10:02:00Z"
        assert answer["nodes"][1]["time_meaning"] == "created_at"

        # A path with no digest on it keeps the ImageTag time unknown.
        no_digest = tool(start="Pod:shop/checkout-7f9c", end_type="Commit")
        assert no_digest["found"]
        assert [n["type"] for n in no_digest["nodes"]] == ["Pod", "ImageTag", "Commit"]
        assert "time" not in no_digest["nodes"][1]


def test_a_path_never_crosses_an_application_from_one_pod_to_another():
    """DEPLOYS links an Application to every pod in its destination namespace.
    Walking in from one pod and out to another would attribute a sibling
    pod's commit to the first pod, so that hop is never taken. Config lineage
    (Pod -> Application -> config Commit) still is."""
    with SessionGraph() as graph:
        for label, key in (("Alert", "a"), ("Pod", "web-1"), ("Pod", "api-1"),
                           ("Application", "app"), ("ImageTag", "api-img"),
                           ("Commit", "api-sha"), ("Commit", "cfg-sha")):
            graph.upsert_node(label, key)
        graph.upsert_edge("Alert", "a", "Pod", "web-1", "FIRED_ON", "c1")
        graph.upsert_edge("Application", "app", "Pod", "web-1", "DEPLOYS", "c2")
        graph.upsert_edge("Application", "app", "Pod", "api-1", "DEPLOYS", "c2")
        graph.upsert_edge("Pod", "api-1", "ImageTag", "api-img", "RUNS_IMAGE", "c3")
        graph.upsert_edge("ImageTag", "api-img", "Commit", "api-sha", "BUILT_FROM", "c4")
        assert graph.shortest_path("Alert", "a", end_label="ImageTag").node_keys == []
        graph.upsert_edge("Application", "app", "Commit", "cfg-sha", "SYNCED_FROM", "c5")
        assert graph.shortest_path("Alert", "a", end_label="Commit").node_keys == [
            "a", "web-1", "app", "cfg-sha",
        ]


def test_equal_length_paths_prefer_the_newest_observation():
    """A pod re-read after a deploy keeps both RUNS_IMAGE links. The path
    through the link seen last wins, whatever the commit keys sort as; the
    older one stays an alternative."""
    with SessionGraph() as graph:
        for call_id, at in (("old", "2026-11-15T10:00:00Z"), ("new", "2026-11-15T10:20:00Z")):
            graph.upsert_tool_call(call_id, src_server="kubernetes", src_tool="pods_get",
                                   called_at=at, mapping_rev="test")
        graph.upsert_node("Pod", "web-1")
        for tag, call_id in (("web:aaa", "old"), ("web:bbb", "new")):
            graph.upsert_node("ImageTag", tag)
            graph.upsert_node("Commit", tag[-3:])
            graph.upsert_edge("Pod", "web-1", "ImageTag", tag, "RUNS_IMAGE", call_id)
            graph.upsert_edge("ImageTag", tag, "Commit", tag[-3:], "BUILT_FROM", call_id)
        path = graph.shortest_path("Pod", "web-1", end_label="Commit")
        assert path.node_keys == ["web-1", "web:bbb", "bbb"]
        assert path.alternatives == ["aaa"]
