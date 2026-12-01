import relate
import pytest

from karto.graph import (
    PathEdge,
    ReadOnlyViolation,
    SessionGraph,
    preflight_query_type,
)

CALLS = {
    "github-1": ("github", "get_pull_request", "2026-11-15T10:01:01Z"),
    "kubernetes-1": ("kubernetes", "pods_list", "2026-11-15T10:03:01Z"),
}

DEMO_NODE_COUNT = 7  # five domain nodes plus two ToolCall nodes
DEMO_EDGE_COUNT = 8  # four graph edges plus four OBSERVED edges

def seed_demo_records(graph: SessionGraph) -> None:
    """Fixed demo-shaped records, written directly rather than through the YAML mapper."""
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
            mapping_rev="test",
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



@pytest.fixture
def graph():
    with SessionGraph() as g:
        seed_demo_records(g)
        yield g


def test_path_queries_work_in_both_directions(graph):
    release = graph.shortest_path("PullRequest", "pr-42", end_label="Pod")
    assert release.found
    assert release.node_keys == [
        "pr-42",
        "sha-a1b2c3d",
        "tag-a1b2c3d",
        "pod-checkout-7f9c",
    ]
    assert release.node_labels == ["PullRequest", "Commit", "ImageTag", "Pod"]
    # Every stored edge points the other way on the release path, from the
    # record that owns the fact to the record it refers to.
    assert release.edges == [
        PathEdge(
            "MERGED_VIA", "Commit", "sha-a1b2c3d", "PullRequest", "pr-42", ["github-1"]
        ),
        PathEdge(
            "BUILT_FROM",
            "ImageTag",
            "tag-a1b2c3d",
            "Commit",
            "sha-a1b2c3d",
            ["kubernetes-1"],
        ),
        PathEdge(
            "RUNS_IMAGE",
            "Pod",
            "pod-checkout-7f9c",
            "ImageTag",
            "tag-a1b2c3d",
            ["kubernetes-1"],
        ),
    ]

    incident = graph.shortest_path("Alert", "alert-1", end_label="PullRequest")
    assert incident.found
    assert incident.node_keys == [
        "alert-1",
        "pod-checkout-7f9c",
        "tag-a1b2c3d",
        "sha-a1b2c3d",
        "pr-42",
    ]
    assert incident.node_labels == ["Alert", "Pod", "ImageTag", "Commit", "PullRequest"]
    assert incident.edges == [
        PathEdge(
            "FIRED_ON", "Alert", "alert-1", "Pod", "pod-checkout-7f9c", ["kubernetes-1"]
        ),
        PathEdge(
            "RUNS_IMAGE",
            "Pod",
            "pod-checkout-7f9c",
            "ImageTag",
            "tag-a1b2c3d",
            ["kubernetes-1"],
        ),
        PathEdge(
            "BUILT_FROM",
            "ImageTag",
            "tag-a1b2c3d",
            "Commit",
            "sha-a1b2c3d",
            ["kubernetes-1"],
        ),
        PathEdge(
            "MERGED_VIA", "Commit", "sha-a1b2c3d", "PullRequest", "pr-42", ["github-1"]
        ),
    ]


def test_stored_direction_is_independent_of_traversal_direction(graph):
    forward = graph.shortest_path(
        "PullRequest", "pr-42", end_label="Pod", end_key="pod-checkout-7f9c"
    )
    backward = graph.shortest_path(
        "Pod", "pod-checkout-7f9c", end_label="PullRequest", end_key="pr-42"
    )
    assert forward.node_keys == list(reversed(backward.node_keys))
    assert forward.node_labels == list(reversed(backward.node_labels))
    assert [edge.type for edge in forward.edges] == list(
        reversed([edge.type for edge in backward.edges])
    )
    # The same relationships still report the same stored endpoints.
    assert forward.edges == list(reversed(backward.edges))


def test_end_by_type_picks_the_shortest_candidate():
    with SessionGraph() as g:
        # Insert the long chain first so insertion order favours the wrong end.
        g.upsert_node("Source", "s")
        g.upsert_node("Middle", "m1")
        g.upsert_node("Middle", "m2")
        g.upsert_node("Target", "far")
        g.upsert_node("Target", "near")
        g.upsert_edge("Source", "s", "Middle", "m1", "STEP", "call-1")
        g.upsert_edge("Middle", "m1", "Middle", "m2", "STEP", "call-1")
        g.upsert_edge("Middle", "m2", "Target", "far", "STEP", "call-1")
        g.upsert_edge("Source", "s", "Target", "near", "STEP", "call-1")

        result = g.shortest_path("Source", "s", end_label="Target")

    assert result.found
    assert result.node_keys == ["s", "near"]


def test_end_by_type_tie_break_is_stable():
    with SessionGraph() as g:
        g.upsert_node("Source", "s")
        g.upsert_node("Target", "t-b")
        g.upsert_node("Target", "t-a")
        g.upsert_edge("Source", "s", "Target", "t-b", "STEP", "call-1")
        g.upsert_edge("Source", "s", "Target", "t-a", "STEP", "call-1")

        result = g.shortest_path("Source", "s", end_label="Target")

    assert result.node_keys == ["s", "t-a"]


def test_equal_keys_across_labels_stay_distinct():
    with SessionGraph() as g:
        g.upsert_node("ImageTag", "a1b2c3d", tag="a1b2c3d")
        g.upsert_node("Commit", "a1b2c3d", sha="a1b2c3d")
        g.upsert_edge(
            "ImageTag", "a1b2c3d", "Commit", "a1b2c3d", "BUILT_FROM", "call-1"
        )

        assert g.node_keys("ImageTag") == ["a1b2c3d"]
        assert g.node_keys("Commit") == ["a1b2c3d"]
        edges = g.db.execute(
            """
            MATCH (a)-[r:BUILT_FROM]->(b)
            RETURN labels(a)[0] AS from_label, a.key AS from_key,
                   labels(b)[0] AS to_label, b.key AS to_key
            """
        ).fetchall()
        assert edges == [
            {
                "from_label": "ImageTag",
                "from_key": "a1b2c3d",
                "to_label": "Commit",
                "to_key": "a1b2c3d",
            }
        ]
        self_edges = g.db.execute(
            "MATCH (a)-[r:BUILT_FROM]->(a) RETURN count(r) AS n"
        ).fetchall()
        assert self_edges[0]["n"] == 0
        reverse = g.db.execute(
            "MATCH (:Commit)-[r:BUILT_FROM]->(:ImageTag) RETURN count(r) AS n"
        ).fetchall()
        assert reverse[0]["n"] == 0

        path = g.shortest_path(
            "ImageTag", "a1b2c3d", end_label="Commit", end_key="a1b2c3d"
        )

    assert path.node_labels == ["ImageTag", "Commit"]


def test_reserved_properties_cannot_overwrite_identity():
    with SessionGraph() as g:
        g.upsert_node("Pod", "original", namespace="default")
        with pytest.raises(ValueError):
            g.upsert_node("Pod", "original", {"key": "overwritten"})
        assert g.node_keys("Pod") == ["original"]

        g.upsert_node("ImageTag", "tag")
        g.upsert_node("Commit", "sha")
        g.upsert_edge("ImageTag", "tag", "Commit", "sha", "BUILT_FROM", "call-1")
        with pytest.raises(ValueError):
            g.upsert_edge(
                "ImageTag",
                "tag",
                "Commit",
                "sha",
                "BUILT_FROM",
                "call-2",
                {"call_ids": ["forged"]},
            )
        call_ids = g.db.execute(
            "MATCH ()-[r:BUILT_FROM]->() RETURN r.call_ids AS ids"
        ).fetchall()

    assert call_ids == [{"ids": ["call-1"]}]


def test_no_path_returns_empty_result(graph):
    assert not graph.shortest_path(
        "PullRequest", "pr-42", end_label="Alert", end_key="alert-1", max_hops=2
    ).found
    assert not graph.shortest_path(
        "PullRequest", "pr-42", end_label="NoSuchLabel"
    ).found


def test_observed_edges_never_form_paths(graph):
    graph.upsert_node("Pod", "pod-other", name="other", namespace="default")
    graph.upsert_tool_call(
        "call-pods-list",
        src_server="kubernetes",
        src_tool="pods_list",
        called_at="2026-11-15T10:03:02Z",
        mapping_rev="test",
    )
    graph.observe("call-pods-list", "Pod", "pod-checkout-7f9c")
    graph.observe("call-pods-list", "Pod", "pod-other")

    assert not graph.shortest_path(
        "Pod", "pod-checkout-7f9c", end_label="Pod", end_key="pod-other", max_hops=4
    ).found

    raw = graph.db.execute(
        """
        MATCH (a:Pod {key: $start})
        MATCH (b:Pod {key: $end})
        MATCH p = shortestPath((a)-[*..4]-(b))
        RETURN [r IN relationships(p) | type(r)] AS types
        """,
        {"start": "pod-checkout-7f9c", "end": "pod-other"},
    ).fetchall()
    assert raw[0]["types"] == ["OBSERVED", "OBSERVED"]


def test_query_type_is_readable_before_execution(graph):
    assert (
        preflight_query_type(graph.db, "MATCH (n:Pod) RETURN n.key")
        == "r"
    )
    assert (
        preflight_query_type(
            graph.db, "CREATE (:Probe {key: $key})", {"key": "probe"}
        )
        == "w"
    )
    assert (
        preflight_query_type(
            graph.db, "MATCH (n:Pod) SET n.probe = true RETURN n.key"
        )
        == "rw"
    )
    assert (
        preflight_query_type(
            graph.db, "CREATE INDEX probe_idx IF NOT EXISTS FOR (n:Probe) ON (n.key)"
        )
        == "s"
    )

    with pytest.raises(ReadOnlyViolation):
        graph.run_read_only("CREATE (:Probe {key: $key})", {"key": "probe"})
    assert graph.node_keys("Probe") == []

    rows = graph.run_read_only("MATCH (n:Pod) RETURN n.key AS key")
    assert rows == [{"key": "pod-checkout-7f9c"}]


def test_single_file_store_roundtrip(tmp_path):
    path = tmp_path / "path_subgraph.rl"
    with SessionGraph(str(path)) as writer:
        seed_demo_records(writer)

    assert path.exists()
    assert path.suffix == ".rl"

    with SessionGraph(str(path)) as reader:
        assert len(reader.node_keys("ToolCall")) == 2
        merged = reader.db.execute(
            "MATCH (:Commit {key:'sha-a1b2c3d'})-[r:MERGED_VIA]->"
            "(:PullRequest {key:'pr-42'}) RETURN r.call_ids AS call_ids"
        ).fetchall()
        assert merged == [{"call_ids": ["github-1"]}]
        assert reader.shortest_path("Alert", "alert-1", end_label="PullRequest").found

    reopened = relate.connect(str(path))
    try:
        counts = reopened.execute(
            "MATCH (n) RETURN count(n) AS nodes"
        ).fetchall()
        edges = reopened.execute(
            "MATCH ()-[r]->() RETURN count(r) AS relationships"
        ).fetchall()
    finally:
        reopened.close()
    assert counts[0]["nodes"] == DEMO_NODE_COUNT
    assert edges[0]["relationships"] == DEMO_EDGE_COUNT


def test_repeated_calls_accumulate_call_ids():
    with SessionGraph() as graph:
        graph.upsert_node("ImageTag", "tag-shared", tag="a1b2c3d")
        graph.upsert_node("Pod", "pod-shared", name="checkout-shared")
        for i in range(20):
            graph.upsert_tool_call(f"call-{i}", src_server="kubernetes", src_tool="pods_get",
                                   called_at="2026-11-15T10:03:01Z", mapping_rev="test")
            graph.upsert_edge("Pod", "pod-shared", "ImageTag", "tag-shared", "RUNS_IMAGE", f"call-{i}")
        rows = graph.db.execute(
            "MATCH (:Pod)-[r:RUNS_IMAGE]->(:ImageTag) RETURN r.call_ids AS ids").fetchall()
        assert rows[0]["ids"] == [f"call-{i}" for i in range(20)]
