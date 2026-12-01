from karto.bench import (
    benchmark_repeated_upserts,
    benchmark_upserts,
    latency_within_gate,
)


def test_write_latency_is_acceptable():
    stats = benchmark_upserts(iterations=200)
    print(
        f"\nwrite latency per mapped call: median={stats.median_ms:.3f} ms, "
        f"p95={stats.p95_ms:.3f} ms, mean={stats.mean_ms:.3f} ms, "
        f"max={stats.max_ms:.3f} ms over {stats.samples} calls"
    )
    assert stats.samples == 200
    assert latency_within_gate(stats), (
        f"median={stats.median_ms:.3f} ms, p95={stats.p95_ms:.3f} ms"
    )


def test_repeated_calls_accumulate_call_ids():
    result = benchmark_repeated_upserts(iterations=200)
    print(
        f"\nrepeated-entity latency: median={result.stats.median_ms:.3f} ms, "
        f"p95={result.stats.p95_ms:.3f} ms, "
        f"{len(result.edge_call_ids)} call IDs on one edge"
    )
    assert result.stats.samples == 200
    assert result.edge_call_ids == [f"call-{i}" for i in range(200)]
