from karto.bench import (
    MEDIAN_LIMIT_MS,
    P95_LIMIT_MS,
    LatencyStats,
)
from karto.graph import PathResult
from karto.spike import (
    DEMO_EDGE_COUNT,
    DEMO_NODE_COUNT,
    gate_checks,
)

FOUND = PathResult(node_keys=["a"], node_labels=["X"], edges=[])
GOOD_LATENCY = LatencyStats(
    samples=200, median_ms=1.0, p95_ms=2.0, mean_ms=1.2, max_ms=5.0
)
BAD_LATENCY = LatencyStats(
    samples=200,
    median_ms=MEDIAN_LIMIT_MS + 1,
    p95_ms=P95_LIMIT_MS + 1,
    mean_ms=MEDIAN_LIMIT_MS + 2,
    max_ms=P95_LIMIT_MS + 10,
)
GOOD_QUERY_TYPES = {"read": "r", "write": "w", "schema": "s"}
GOOD_FILE_STORE = {
    "exists": True,
    "nodes": DEMO_NODE_COUNT,
    "edges": DEMO_EDGE_COUNT,
}
GOOD_PROXY = {"session_stable": True}


def checks(**overrides):
    arguments = {
        "release": FOUND,
        "incident": FOUND,
        "query_types": GOOD_QUERY_TYPES,
        "latency": GOOD_LATENCY,
        "file_store": GOOD_FILE_STORE,
        "proxy_result": GOOD_PROXY,
    }
    arguments.update(overrides)
    return gate_checks(**arguments)


def test_gate_passes_when_every_check_passes():
    assert all(checks().values())


def test_gate_rejects_unacceptable_write_latency():
    result = checks(latency=BAD_LATENCY)
    assert result["write latency within gate"] is False
    assert not all(result.values())


def test_gate_rejects_wrong_plan_time_query_type():
    result = checks(query_types={**GOOD_QUERY_TYPES, "write": "rw"})
    assert result["plan-time query types"] is False
    assert not all(result.values())


def test_gate_rejects_wrong_reopened_store_counts():
    result = checks(file_store={**GOOD_FILE_STORE, "nodes": DEMO_NODE_COUNT + 1})
    assert result["file store round-trip counts"] is False
    assert not all(result.values())
