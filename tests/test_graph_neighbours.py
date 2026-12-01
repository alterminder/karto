"""The local, read-only ``graph_neighbours`` tool."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from karto.graph import SessionGraph
from karto.graph_tools import (
    DEFAULT_NEIGHBOUR_LIMIT,
    HARD_MAX_DEPTH,
    HARD_MAX_LIMIT,
    GraphNeighboursTool,
    GraphPathError,
    QueryTimeout,
)
from karto.mapper import Mapper

ROOT = Path(__file__).resolve().parents[1]
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"


def _tool(graph, **kwargs):
    mapper = Mapper.from_directory(graph, ROOT / "mappings")
    return GraphNeighboursTool(graph, mapper, **kwargs), mapper


def _linked_graph():
    graph = SessionGraph()
    graph.upsert_node(
        "PullRequest", "42", time="2026-11-15T10:01:00Z", time_meaning="merged_at"
    )
    graph.upsert_node("Commit", SHA, time="2026-11-15T09:55:00Z")
    graph.upsert_tool_call(
        "call1",
        src_server="github",
        src_tool="github_list_commits",
        called_at="2026-11-15T10:00:00Z",
        mapping_rev="rev1",
    )
    graph.upsert_edge(
        "Commit",
        SHA,
        "PullRequest",
        "42",
        "MERGED_VIA",
        "call1",
        {"join_key": "Commit.pr_number -> PullRequest.number", "join_value": "42"},
        rule="Commit.pr_number -> PullRequest.number",
        basis="join",
        match="exact",
    )
    graph.observe("call1", "PullRequest", "42")
    return graph


def test_neighbours_carry_edge_direction_join_values_receipts_and_source_times():
    with _linked_graph() as graph:
        tool, _ = _tool(graph)
        answer = tool(record="PullRequest:42")
    assert [e["node"]["type"] for e in answer["neighbours"]] == ["Commit"]
    entry = answer["neighbours"][0]
    assert entry["depth"] == 1
    # Source times come from the record, never from called_at.
    assert entry["node"]["time"] == "2026-11-15T09:55:00Z"
    edge = entry["edges"][0]
    assert edge["type"] == "MERGED_VIA"
    # Stored direction is kept, and the step direction is relative to the record.
    assert edge["from"] == {"type": "Commit", "key": SHA}
    assert edge["to"] == {"type": "PullRequest", "key": "42"}
    assert edge["direction"] == "in"
    assert edge["join_key"] == "Commit.pr_number -> PullRequest.number"
    assert edge["join_value"] == "42"
    assert edge["basis"] == "join"
    assert edge["rules"] == ["Commit.pr_number -> PullRequest.number"]
    assert edge["match"] == "exact"
    # Receipts: call ids resolved to server, tool and time.
    assert edge["call_ids"] == ["call1"]
    assert edge["calls"] == [
        {
            "call_id": "call1",
            "server": "github",
            "tool": "github_list_commits",
            "called_at": "2026-11-15T10:00:00Z",
            "mapping_rev": "rev1",
        }
    ]
    assert answer["truncated"] is False
    assert "linked" in answer["summary"] and "cause" not in answer["summary"]
    assert answer["mermaid"].startswith("flowchart LR")
    assert "MERGED_VIA" in answer["mermaid"]


def test_observed_edges_are_never_traversed():
    with _linked_graph() as graph:
        tool, _ = _tool(graph)
        answer = tool(record="PullRequest:42", depth=2)
    # The ToolCall is linked to the record only through OBSERVED: it must
    # never appear as a neighbour or an edge, at any depth.
    for entry in answer["neighbours"]:
        assert entry["node"]["type"] != "ToolCall"
        for edge in entry["edges"]:
            assert edge["type"] != "OBSERVED"
            assert edge["from"]["type"] != "ToolCall"
            assert edge["to"]["type"] != "ToolCall"


def test_limit_caps_neighbours_and_says_truncated():
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "42")
        for key in ("aaa", "bbb", "ccc"):
            graph.upsert_node("Commit", key)
            graph.upsert_edge("Commit", key, "PullRequest", "42", "MERGED_VIA", "c1")
        tool, mapper = _tool(graph)
        full = tool(record="PullRequest:42")
        capped = tool(record="PullRequest:42", limit=2)
        assert len(full["neighbours"]) == 3 and full["truncated"] is False
        assert len(capped["neighbours"]) == 2 and capped["truncated"] is True
        # The node cap counts as truncation too: a missing edge cannot be
        # presented as proof of no relation.
        mapper.truncated = True
        assert tool(record="PullRequest:42")["truncated"] is True


def test_direction_and_edge_type_filters():
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "42")
        graph.upsert_node("Commit", "aaa")
        graph.upsert_node("Pod", "shop/checkout")
        graph.upsert_edge("Commit", "aaa", "PullRequest", "42", "MERGED_VIA", "c1")
        graph.upsert_edge("PullRequest", "42", "Pod", "shop/checkout", "LINK", "c1")
        tool, _ = _tool(graph)
        out = tool(record="PullRequest:42", direction="out")
        inn = tool(record="PullRequest:42", direction="in")
        assert [e["node"]["type"] for e in out["neighbours"]] == ["Pod"]
        assert out["neighbours"][0]["edges"][0]["direction"] == "out"
        assert [e["node"]["type"] for e in inn["neighbours"]] == ["Commit"]
        only = tool(record="PullRequest:42", edge_types=["MERGED_VIA"])
        assert [e["node"]["type"] for e in only["neighbours"]] == ["Commit"]
        assert only["edge_types"] == ["MERGED_VIA"]


def test_depth_two_reaches_through_the_intermediate_and_stays_capped():
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "42")
        graph.upsert_node("Commit", "aaa")
        graph.upsert_node("ImageTag", "img1")
        graph.upsert_edge("Commit", "aaa", "PullRequest", "42", "MERGED_VIA", "c1")
        graph.upsert_edge("ImageTag", "img1", "Commit", "aaa", "BUILT_FROM", "c1")
        tool, _ = _tool(graph)
        one = tool(record="PullRequest:42", depth=1)
        assert [e["node"]["type"] for e in one["neighbours"]] == ["Commit"]
        two = tool(record="PullRequest:42", depth=2)
        assert [(e["node"]["type"], e["depth"]) for e in two["neighbours"]] == [
            ("Commit", 1),
            ("ImageTag", 2),
        ]
        through = two["neighbours"][1]["through"]
        assert through == {"type": "Commit", "key": "aaa"}
        assert DEFAULT_NEIGHBOUR_LIMIT == 25


def test_depth_and_limit_are_validated_not_clamped():
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "42")
        graph.upsert_node("Commit", "aaa")
        graph.upsert_edge("Commit", "aaa", "PullRequest", "42", "MERGED_VIA", "c1")
        tool, _ = _tool(graph)
        # Out of range is refused; the tool never silently clamps.
        for depth in (0, -1, HARD_MAX_DEPTH + 1, HARD_MAX_DEPTH + 5, True, 1.5, "1"):
            with pytest.raises(GraphPathError, match="depth"):
                tool(record="PullRequest:42", depth=depth)
        for limit in (0, -1, HARD_MAX_LIMIT + 1, HARD_MAX_LIMIT + 50, True, 2.5, "25"):
            with pytest.raises(GraphPathError, match="limit"):
                tool(record="PullRequest:42", limit=limit)
        assert tool(record="PullRequest:42", depth=HARD_MAX_DEPTH)["depth"] == 2
        assert tool(record="PullRequest:42", limit=HARD_MAX_LIMIT)["neighbours"]


def test_reads_are_limited_and_flag_truncated():
    # Each neighbour read carries a LIMIT: a high-degree record can never
    # make the tool scan an unbounded fan-out. When the read is capped the
    # answer says truncated, so a missing link is never proof of no link.
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "42")
        for i in range(HARD_MAX_LIMIT + 20):
            graph.upsert_node("Commit", f"c{i:03d}")
            graph.upsert_edge("Commit", f"c{i:03d}", "PullRequest", "42", "LINK", "c1")
        tool, _ = _tool(graph)
        # The filter matches nothing: entries cannot set the flag, so
        # truncated can only come from the capped read.
        none = tool(record="PullRequest:42", edge_types=["NOPE"])
        assert none["neighbours"] == []
        assert none["truncated"] is True
        full = tool(record="PullRequest:42", limit=HARD_MAX_LIMIT)
        assert full["truncated"] is True
    with SessionGraph() as graph:
        graph.upsert_node("PullRequest", "42")
        graph.upsert_node("Commit", "aaa")
        graph.upsert_edge("Commit", "aaa", "PullRequest", "42", "MERGED_VIA", "c1")
        tool, _ = _tool(graph)
        answer = tool(record="PullRequest:42", edge_types=["NOPE"])
        assert answer["neighbours"] == [] and answer["truncated"] is False


def test_missing_record_says_not_in_graph_and_bad_input_is_refused():
    with _linked_graph() as graph:
        tool, _ = _tool(graph)
        missing = tool(record="Pod:absent")
        assert missing["neighbours"] == []
        assert "in this session graph" in missing["summary"]
        with pytest.raises(GraphPathError):
            tool(record="Pod")
        with pytest.raises(GraphPathError):
            tool(record={"type": "Rogue", "key": "x"})
        with pytest.raises(GraphPathError):
            tool(record="PullRequest:42", direction="sideways")
        with pytest.raises(GraphPathError):
            tool(record="PullRequest:42", edge_types=["LINK`|`X"])
        # The error never echoes the injected expression.
        with pytest.raises(GraphPathError) as excinfo:
            tool(record={"type": "Rogue", "key": "x"})
        assert "Rogue" not in str(excinfo.value)


def test_query_timeout_is_enforced():
    with _linked_graph() as graph:
        tool, _ = _tool(graph, query_timeout=0.01)
        original = tool._neighbors

        def slow(db, node, **kwargs):
            time.sleep(0.1)
            return original(db, node)

        tool._neighbors = slow
        with pytest.raises(QueryTimeout):
            tool(record="PullRequest:42")
