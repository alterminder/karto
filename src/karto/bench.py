"""Write-latency benchmark for the mapper's per-call upserts."""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass

from .graph import SessionGraph

MEDIAN_LIMIT_MS = 50.0
P95_LIMIT_MS = 100.0


@dataclass(frozen=True)
class LatencyStats:
    samples: int
    median_ms: float
    p95_ms: float
    mean_ms: float
    max_ms: float


@dataclass(frozen=True)
class RepeatedUpsertBenchmark:
    stats: LatencyStats
    edge_call_ids: list[str]


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, max(0, round(pct / 100 * (len(sorted_values) - 1))))
    return sorted_values[index]


def _stats(samples: list[float]) -> LatencyStats:
    ordered = sorted(samples)
    return LatencyStats(
        samples=len(ordered),
        median_ms=statistics.median(ordered),
        p95_ms=_percentile(ordered, 95),
        mean_ms=statistics.fmean(ordered),
        max_ms=ordered[-1],
    )


def latency_within_gate(stats: LatencyStats) -> bool:
    """The latency half of the spike's single GO definition."""
    return stats.median_ms < MEDIAN_LIMIT_MS and stats.p95_ms < P95_LIMIT_MS


def benchmark_upserts(iterations: int = 200) -> LatencyStats:
    """Time four statements per iteration, one record each, on a fresh pair.

    One mapped call is the expected mapper write set for a single record: the
    node, its ToolCall, the OBSERVED edge, and one graph edge. Because every
    iteration introduces a new Pod it also creates a new graph edge, so the
    ``call_ids`` append is exercised but never accumulates.
    """
    graph = SessionGraph()
    try:
        graph.upsert_node("ImageTag", "tag-a1b2c3d", tag="a1b2c3d")
        samples: list[float] = []
        for i in range(iterations):
            call_id = f"call-{i}"
            pod_key = f"pod-{i}"
            started = time.perf_counter()
            graph.upsert_node(
                "Pod",
                pod_key,
                name=f"checkout-{i}",
                namespace="default",
                started_at="2026-11-15T10:03:00Z",
            )
            graph.upsert_tool_call(
                call_id,
                src_server="kubernetes",
                src_tool="pods_list",
                called_at="2026-11-15T10:03:01Z",
                mapping_rev="spike",
            )
            graph.observe(call_id, "Pod", pod_key)
            graph.upsert_edge("Pod", pod_key, "ImageTag", "tag-a1b2c3d", "RUNS_IMAGE", call_id)
            samples.append((time.perf_counter() - started) * 1000)
        return _stats(samples)
    finally:
        graph.close()


def benchmark_repeated_upserts(iterations: int = 200) -> RepeatedUpsertBenchmark:
    """Time the same four statements against one Pod and one existing edge.

    Every iteration targets the same Pod, ImageTag and RUNS_IMAGE edge, so the
    edge's ``call_ids`` list grows with each call. The returned IDs are read
    back from the store so a caller can verify the append accumulated.
    """
    graph = SessionGraph()
    try:
        graph.upsert_node("ImageTag", "tag-shared", tag="a1b2c3d")
        graph.upsert_node(
            "Pod",
            "pod-shared",
            name="checkout-shared",
            namespace="default",
            started_at="2026-11-15T10:03:00Z",
        )
        samples: list[float] = []
        for i in range(iterations):
            call_id = f"call-{i}"
            started = time.perf_counter()
            graph.upsert_node(
                "Pod",
                "pod-shared",
                name="checkout-shared",
                namespace="default",
                started_at="2026-11-15T10:03:00Z",
            )
            graph.upsert_tool_call(
                call_id,
                src_server="kubernetes",
                src_tool="pods_list",
                called_at="2026-11-15T10:03:01Z",
                mapping_rev="spike",
            )
            graph.observe(call_id, "Pod", "pod-shared")
            graph.upsert_edge(
                "Pod", "pod-shared", "ImageTag", "tag-shared", "RUNS_IMAGE", call_id
            )
            samples.append((time.perf_counter() - started) * 1000)
        rows = graph.db.execute(
            "MATCH (:Pod {key: 'pod-shared'})-[r:RUNS_IMAGE]->"
            "(:ImageTag {key: 'tag-shared'}) RETURN r.call_ids AS call_ids"
        ).fetchall()
        call_ids = list(rows[0]["call_ids"]) if rows else []
        return RepeatedUpsertBenchmark(stats=_stats(samples), edge_call_ids=call_ids)
    finally:
        graph.close()
