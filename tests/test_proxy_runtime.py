import asyncio
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastmcp import Client

from karto import mapper as mapper_module
from karto.config import (
    build_runtime,
    load_settings,
    mcp_config,
)
from karto.proxy import CallRecorder

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
POD_UID = "6f1c2a3e-4b5d-4e7f-8a9b-0c1d2e3f4a5b"
CHECKOUT_ALERT = "CheckoutHigh5xx/shop/checkout-7f9c"


def counts(runtime):
    nodes = runtime.graph.db.execute(
        "MATCH (n) RETURN count(n) AS n"
    ).fetchall()[0]["n"]
    edges = runtime.graph.db.execute(
        "MATCH ()-[r]->() RETURN count(r) AS n"
    ).fetchall()[0]["n"]
    return nodes, edges


def test_proxy_settings_and_generated_mcp_config():
    settings = load_settings(ROOT / "proxy.yaml")

    assert settings.mappings_dir == (ROOT / "mappings").resolve()
    assert settings.node_cap == 500
    assert [upstream.name for upstream in settings.upstreams] == [
        "github",
        "kubernetes",
        "grafana",
    ]
    by_name = {upstream.name: upstream for upstream in settings.upstreams}
    assert by_name["github"].prefix == "github"
    assert by_name["github"].command == (
        "python",
        "-m",
        "karto.stubs.fixtures",
        "github",
    )
    assert by_name["github"].env == ("GITHUB_PERSONAL_ACCESS_TOKEN",)
    assert by_name["kubernetes"].env == ("KUBECONFIG",)
    assert by_name["grafana"].env == (
        "GRAFANA_URL",
        "GRAFANA_SERVICE_ACCOUNT_TOKEN",
    )

    config = mcp_config(settings)
    assert set(config["mcpServers"]) == {"github", "kubernetes", "grafana"}
    assert config["mcpServers"]["github"]["command"] == sys.executable
    assert config["mcpServers"]["github"]["args"] == [
        "-m",
        "karto.stubs.fixtures",
        "github",
    ]


def test_end_to_end_through_proxy_middleware(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool(
                "github_list_pull_requests", {"owner": "demo", "repo": "shop"}
            )
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            await client.call_tool(
                "github_list_commits", {"owner": "demo", "repo": "shop"}
            )
            pods = await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool(
                "grafana_alerting_rules_read",
                {"operation": "get", "rule_uid": "checkout-high-5xx"},
            )
            await client.call_tool(
                "grafana_alerting_rules_read",
                {"operation": "get", "rule_uid": "prometheus-config-reload"},
            )
            return pods

    try:
        pods_result = asyncio.run(scenario())

        assert re.fullmatch(r"[0-9a-f]{32}", runtime.run_id)
        assert runtime.mapper.graph is runtime.graph
        assert counts(runtime) == (29, 37)
        assert runtime.mapper.node_count == 29

        types = {
            row["label"]: row["n"]
            for row in runtime.graph.db.execute(
                "MATCH (n) RETURN labels(n)[0] AS label, count(n) AS n"
            ).fetchall()
        }
        assert types == {
            "Alert": 2,
            "Commit": 5,
            "ImageTag": 5,
            "Pod": 6,
            "PullRequest": 5,
            "ToolCall": 6,
        }
        edges = {
            row["type"]: row["n"]
            for row in runtime.graph.db.execute(
                "MATCH ()-[r]->() RETURN type(r) AS type, count(r) AS n"
            ).fetchall()
        }
        assert edges == {
            "OBSERVED": 24,
            "MERGED_VIA": 5,
            "RUNS_IMAGE": 6,
            "BUILT_FROM": 1,
            "FIRED_ON": 1,
        }

        assert runtime.mapper.join_stats() == {
            "Commit.repo+pr_number -> PullRequest.repo+number": {
                "matched": 5,
                "dangling": 0,
            },
            "Application.source_repo+sync_revision -> Commit.repo+sha": {
                "matched": 0,
                "dangling": 0,
            },
            "ImageTag.tag -> Commit.sha": {"matched": 1, "dangling": 8},
            "Event.namespace+object_name -> Pod.namespace+name": {
                "matched": 0,
                "dangling": 6,
            },
            "Alert.namespace+pod -> Pod.namespace+name": {
                "matched": 1,
                "dangling": 6,
            },
            "Freight.image_repo+tag -> ImageTag.repository+tag": {"matched": 0, "dangling": 5},
            "Stage.namespace+freight -> Freight.namespace+name": {
                "matched": 0,
                "dangling": 0,
            },
            "Application.destination_namespace -> Pod.namespace": {
                "matched": 0,
                "dangling": 6,
            },
            "Stage.namespace+name -> Application.authorized_stage": {
                "matched": 0,
                "dangling": 0,
            },
            "Flow.src_namespace+src_pod -> Pod.namespace+name": {
                "matched": 0,
                "dangling": 6,
            },
            "Flow.dst_namespace+dst_pod -> Pod.namespace+name": {
                "matched": 0,
                "dangling": 6,
            },
            "Flow.ingress_denied_by[*] -> Policy.namespace+name": {
                "matched": 0,
                "dangling": 0,
            },
            "Flow.egress_denied_by[*] -> Policy.namespace+name": {
                "matched": 0,
                "dangling": 0,
            },
            "ImageTag.repository+tag -> ImageDigest.repository+tag": {
                "matched": 0,
                "dangling": 5,
            },
            "ImageDigest.revision_label -> Commit.sha": {
                "matched": 0,
                "dangling": 5,
            },
            "Metric.namespace+pod -> Pod.namespace+name": {
                "matched": 0,
                "dangling": 6,
            },
            "Volume.pvc_namespace+pvc_name -> PVC.namespace+name": {
                "matched": 0,
                "dangling": 0,
            },
            "PVC.namespace+pod_names[*] -> Pod.namespace+name": {
                "matched": 0,
                "dangling": 6,
            },
            "Certificate.namespace+secret_name -> Ingress.namespace+secret_names[*]": {
                "matched": 0,
                "dangling": 0,
            },
            "Certificate.namespace+secret_name -> Gateway.secret_refs[*]": {
                "matched": 0,
                "dangling": 0,
            },
            "PodLog.namespace+pod -> Pod.namespace+name": {
                "matched": 0,
                "dangling": 6,
            },
            "LokiLog.namespace+pod -> Pod.namespace+name": {
                "matched": 0,
                "dangling": 6,
            },
        }

        pr_to_pod = runtime.graph.shortest_path(
            "PullRequest",
            "demo/shop#42",
            end_label="Pod",
            end_key="shop/checkout-7f9c",
        )
        assert pr_to_pod.found
        assert pr_to_pod.node_keys == [
            "demo/shop#42",
            "demo/shop@" + SHA,
            f"ghcr.io/demo/shop-checkout:{SHA}",
            "shop/checkout-7f9c",
        ]
        assert pr_to_pod.node_labels == [
            "PullRequest",
            "Commit",
            "ImageTag",
            "Pod",
        ]

        alert_to_pr = runtime.graph.shortest_path(
            "Alert", CHECKOUT_ALERT, end_label="PullRequest", end_key="demo/shop#42"
        )
        assert alert_to_pr.found
        assert alert_to_pr.node_keys == [
            CHECKOUT_ALERT,
            "shop/checkout-7f9c",
            f"ghcr.io/demo/shop-checkout:{SHA}",
            "demo/shop@" + SHA,
            "demo/shop#42",
        ]
        assert alert_to_pr.node_labels == [
            "Alert",
            "Pod",
            "ImageTag",
            "Commit",
            "PullRequest",
        ]

        unrelated = runtime.graph.shortest_path(
            "Alert",
            "PrometheusConfigReloadFailed/monitoring/prometheus-0",
            end_label="Pod",
            end_key="shop/checkout-7f9c",
        )
        assert not unrelated.found

        node_props = json.dumps(
            [
                row["props"]
                for row in runtime.graph.db.execute(
                    "MATCH (n) RETURN properties(n) AS props"
                ).fetchall()
            ]
        )
        edge_props = json.dumps(
            [
                row["props"]
                for row in runtime.graph.db.execute(
                    "MATCH ()-[r]->() RETURN properties(r) AS props"
                ).fetchall()
            ]
        )
        assert TOKEN not in node_props
        assert TOKEN not in edge_props
        assert "demo/shop@" + SHA in runtime.graph.node_keys("Commit")
        assert f"ghcr.io/demo/shop-checkout:{SHA}" in runtime.graph.node_keys("ImageTag")
        pod = runtime.graph.db.execute(
            "MATCH (n:Pod {key: $key}) RETURN n.uid AS uid, n.time AS time",
            {"key": "shop/checkout-7f9c"},
        ).fetchall()[0]
        assert pod["uid"] == POD_UID
        assert pod["time"] == "2026-11-15T10:03:00Z"

        returned = pods_result.content[0].text
        assert TOKEN in returned

        call_ids = runtime.graph.db.execute(
            "MATCH ()-[r]->() RETURN r.call_ids AS call_ids"
        ).fetchall()
        assert len(call_ids) == 37
        assert all(row["call_ids"] for row in call_ids)
    finally:
        runtime.close()


@pytest.mark.parametrize("mapping_fails", [False, True])
def test_call_timing_accounts_for_upstream_processing_and_ledger(monkeypatch, tmp_path, mapping_fails):
    import time
    from datetime import datetime

    from fastmcp.tools import ToolResult
    from mcp.types import CallToolResult
    from karto.incidents import read_incident

    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    runtime.recorder.router.register("github", ["get_commit"], "github")
    result = ToolResult(content="héllo " + TOKEN, structured_content={"sha": SHA})
    original_process = runtime.recorder.processor
    original_open = Path.open

    def slow_process(record):
        time.sleep(0.02)
        if mapping_fails:
            raise RuntimeError("mapping failed " + TOKEN)
        original_process(record)

    def slow_open(path, *args, **kwargs):
        if path.name == "calls.jsonl":
            time.sleep(0.02)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(runtime.recorder, "processor", slow_process)
    monkeypatch.setattr(Path, "open", slow_open)

    async def upstream(context):
        await asyncio.sleep(0.04)
        return result

    async def scenario():
        for index in range(2):
            if index:
                await asyncio.sleep(0.06)
            returned = await runtime.recorder.on_call_tool(
                _fake_context("github_get_commit"), upstream
            )
            assert returned is result

    try:
        asyncio.run(scenario())
        live = read_incident(tmp_path, runtime.run_id)["timing"]
    finally:
        runtime.close()

    raw = (runtime.ledger.directory / "calls.jsonl").read_text()
    assert TOKEN not in raw
    calls = [r for line in raw.splitlines() if (r := json.loads(line))["record"] == "tool_call"]
    assert len(calls) == 2
    wire = CallToolResult(content=result.content, structuredContent=result.structured_content)
    size = len(wire.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8"))
    for call in calls:
        assert call["response_bytes"] == size
        assert call["response_tokens_estimate"] == size / 4
        assert call["upstream_ms"] >= 40
        assert call["proxy_ms"] >= 40
        assert call["duration_ms"] == pytest.approx(call["upstream_ms"] + call["proxy_ms"])
        elapsed = (datetime.fromisoformat(call["ended_at"]) - datetime.fromisoformat(call["started_at"])).total_seconds() * 1000
        assert elapsed == pytest.approx(call["duration_ms"], abs=0.01)
    checked = json.loads((runtime.ledger.directory / "checked.json").read_text())
    timing = checked["timing"]
    assert timing == live == read_incident(tmp_path, runtime.run_id)["timing"]
    assert timing["call_count"] == 2
    assert timing["agent_ms"] >= 60
    assert timing["overlap_ms"] == pytest.approx(0, abs=0.01)
    assert timing["upstream_ms"] == pytest.approx(sum(c["upstream_ms"] for c in calls))
    assert timing["proxy_ms"] == pytest.approx(sum(c["proxy_ms"] for c in calls))
    assert timing["wall_ms"] == pytest.approx(timing["upstream_ms"] + timing["proxy_ms"] + timing["agent_ms"])
    assert timing["response_tokens_estimate"] == size / 2
    assert timing["top_tools"] == [{"server": "github", "tool": "get_commit", "call_count": 2, "response_bytes": size * 2, "response_tokens_estimate": size / 2}]


@pytest.mark.parametrize("cancel_during_append", [False, True])
def test_slow_timing_append_keeps_loop_responsive_and_flushes_on_close(
    monkeypatch, tmp_path, cancel_during_append
):
    import threading

    from fastmcp.tools import ToolResult

    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    runtime.recorder.router.register("github", ["get_commit"], "github")
    result = ToolResult(structured_content={"sha": SHA})
    original_open = Path.open
    opened = threading.Event()
    heartbeat = threading.Event()
    heartbeat_before_write = []

    def slow_open(path, *args, **kwargs):
        if path.name == "calls.jsonl":
            opened.set()
            heartbeat_before_write.append(heartbeat.wait(timeout=1))
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", slow_open)

    async def upstream(context):
        return result

    async def scenario():
        context = _fake_context("github_get_commit")
        context.message.arguments = {"owner": "demo", "repo": "shop", "sha": SHA}
        call = asyncio.create_task(runtime.recorder.on_call_tool(context, upstream))
        try:
            async with asyncio.timeout(2):
                while not opened.is_set():
                    await asyncio.sleep(0.001)
            if cancel_during_append:
                call.cancel()
            heartbeat.set()
            if cancel_during_append:
                with pytest.raises(asyncio.CancelledError):
                    await call
            else:
                assert await call is result
        finally:
            heartbeat.set()
            runtime.close()
        checked = json.loads((runtime.ledger.directory / "checked.json").read_text())
        assert checked["timing"]["call_count"] == 1
        assert checked["timing"]["partial"] is False
        assert checked["node_counts"]["ToolCall"] == 1

    try:
        asyncio.run(scenario())
        assert heartbeat_before_write == [True]
    finally:
        heartbeat.set()
        runtime.close()


def test_cancelled_upstream_is_timed_and_cancellation_propagates(tmp_path):
    from fastmcp.tools import ToolResult

    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    runtime.recorder.router.register("github", ["get_commit"], "github")
    result = ToolResult(content="completed")

    async def completed(context):
        return result

    async def scenario():
        entered = asyncio.Event()

        async def upstream(context):
            entered.set()
            await asyncio.Event().wait()

        assert await runtime.recorder.on_call_tool(
            _fake_context("github_get_commit"), completed
        ) is result
        cancelled = asyncio.create_task(runtime.recorder.on_call_tool(
            _fake_context("github_get_commit"), upstream
        ))
        await entered.wait()
        cancelled.cancel(TOKEN)
        with pytest.raises(asyncio.CancelledError):
            await cancelled

    try:
        asyncio.run(scenario())
    finally:
        runtime.close()
    raw = (runtime.ledger.directory / "calls.jsonl").read_text()
    calls = [c for line in raw.splitlines() if (c := json.loads(line))["record"] == "tool_call"]
    assert len(calls) == 2
    assert calls[-1]["upstream_error"] is True
    assert calls[-1]["response_bytes"] is None
    assert calls[-1]["upstream_ms"] > 0
    assert TOKEN not in raw
    checked = json.loads((runtime.ledger.directory / "checked.json").read_text())
    assert checked["timing"]["call_count"] == 2
    assert checked["timing"]["unknown_response_sizes"] == 1
    assert checked["timing"]["partial"] is False


def test_failed_upstream_is_timed_without_persisting_the_exception(tmp_path):
    from karto.incidents import read_incident

    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    runtime.recorder.router.register("github", ["get_commit"], "github")
    failure = RuntimeError(TOKEN)

    async def upstream(context):
        await asyncio.sleep(0.01)
        raise failure

    try:
        with pytest.raises(RuntimeError) as caught:
            asyncio.run(runtime.recorder.on_call_tool(_fake_context("github_get_commit"), upstream))
        assert caught.value is failure
        raw = (runtime.ledger.directory / "calls.jsonl").read_text()
        assert TOKEN not in raw
        call = json.loads(raw.splitlines()[-1])
        assert call["upstream_error"] is True and call["upstream_ms"] >= 10
        assert call["response_bytes"] is None
        summary = read_incident(tmp_path, runtime.run_id)["timing"]
        assert summary["call_count"] == 1 and summary["unknown_response_sizes"] == 1
    finally:
        runtime.close()


def test_mapping_failure_never_blocks_the_agent(monkeypatch, tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    def explode(*args, **kwargs):
        raise RuntimeError("mapping exploded")

    monkeypatch.setattr(runtime.mapper, "map_call", explode)

    async def scenario():
        async with Client(runtime.proxy) as client:
            return await client.call_tool(
                "github_get_commit",
                {"owner": "demo", "repo": "shop", "sha": SHA},
            )

    try:
        result = asyncio.run(scenario())
        assert result.content
        assert result.content[0].text
        assert counts(runtime) == (0, 0)
    finally:
        runtime.close()


def test_secret_in_mapped_commit_message_is_redacted_before_graph_write(tmp_path):
    # Integration: a secret-looking value travels through a real mapped property
    # (commit.message) over the proxy. The agent gets the original; the graph
    # gets a redacted copy, with the SHA join key intact.
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    secret_sha = "2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c"

    async def scenario():
        async with Client(runtime.proxy) as client:
            return await client.call_tool(
                "github_get_commit",
                {"owner": "demo", "repo": "shop", "sha": secret_sha},
            )

    try:
        result = asyncio.run(scenario())
        assert TOKEN in result.content[0].text

        assert "demo/shop@" + secret_sha in runtime.graph.node_keys("Commit")
        commit = runtime.graph.db.execute(
            "MATCH (n:Commit {key: $key}) RETURN properties(n) AS props",
            {"key": "demo/shop@" + secret_sha},
        ).fetchall()[0]["props"]
        # The secret-bearing commit.message is sanitised before the graph write:
        # the field is dropped (or redacted), never stored with the token.
        assert TOKEN not in json.dumps(commit)
        assert "message" not in commit or TOKEN not in commit["message"]

        node_props = json.dumps(
            [
                row["props"]
                for row in runtime.graph.db.execute(
                    "MATCH (n) RETURN properties(n) AS props"
                ).fetchall()
            ]
        )
        edge_props = json.dumps(
            [
                row["props"]
                for row in runtime.graph.db.execute(
                    "MATCH ()-[r]->() RETURN properties(r) AS props"
                ).fetchall()
            ]
        )
        assert TOKEN not in node_props
        assert TOKEN not in edge_props
    finally:
        runtime.close()


def test_runtime_recorder_retains_no_unredacted_results(tmp_path):
    # Fix #10: the runtime keeps only minimal redacted metadata. Arguments and
    # results are dropped from the retained history; the mapper still sees the
    # full record and populates the graph.
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    assert runtime.recorder.retain_results is False
    assert runtime.recorder.history_limit == 100

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool(
                "github_get_commit",
                {
                    "owner": "demo",
                    "repo": "shop",
                    "sha": "2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c",
                },
            )
            await client.call_tool("kubernetes_pods_list", {})

    try:
        asyncio.run(scenario())
        assert len(runtime.recorder.calls) == 2
        for call in runtime.recorder.calls:
            assert call.result is None
            assert call.text is None
            assert call.arguments == {}
            assert call.call_id and call.server and call.tool and call.exposed_name
        assert runtime.graph.node_keys("Commit")
        assert runtime.graph.node_keys("Pod")
        assert runtime.mapper.node_count > 0
    finally:
        runtime.close()


def _fake_context(exposed_name):
    return SimpleNamespace(
        message=SimpleNamespace(name=exposed_name, arguments={}),
        fastmcp_context=None,
    )


def test_runtime_call_history_is_bounded(tmp_path):
    # Round-2 fix #4: the runtime metadata list keeps only the last 100 calls,
    # including unmapped ones, so it cannot grow without bound.
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    runtime.recorder.router.register("github", (f"unmapped_{i}" for i in range(105)), "github")
    try:
        for index in range(105):
            asyncio.run(runtime.recorder._capture(
                _fake_context(f"github_unmapped_{index}"), None
            ))
        assert len(runtime.recorder.calls) == 100
        assert runtime.recorder.calls[0].exposed_name == "github_unmapped_5"
        assert runtime.recorder.calls[-1].exposed_name == "github_unmapped_104"
        for call in runtime.recorder.calls:
            assert call.result is None
            assert call.text is None
            assert call.arguments == {}
    finally:
        runtime.close()


def test_call_recorder_limit_keeps_full_records_for_the_processor():
    # The bound applies only to retained history; the processor still receives
    # every transient full record. Spike recorders stay unbounded by default.
    seen = []
    recorder = CallRecorder(
        ["github"], processor=seen.append, retain_results=False, history_limit=2
    )
    recorder.router.register("github", (f"t{i}" for i in range(5)), "github")
    for index in range(5):
        result = SimpleNamespace(
            structured_content=None,
            content=[SimpleNamespace(text=f"result {index}")],
        )
        asyncio.run(recorder._capture(_fake_context(f"github_t{index}"), result))
    assert len(recorder.calls) == 2
    assert [call.exposed_name for call in recorder.calls] == [
        "github_t3", "github_t4"
    ]
    assert all(call.text is None for call in recorder.calls)
    assert len(seen) == 5
    assert [record.text for record in seen] == [f"result {i}" for i in range(5)]

    unbounded = CallRecorder(["github"])
    unbounded.router.register("github", (f"t{i}" for i in range(5)), "github")
    assert unbounded.history_limit is None
    for index in range(5):
        asyncio.run(unbounded._capture(_fake_context(f"github_t{index}"), None))
    assert len(unbounded.calls) == 5


_DEEP = 2000
_DEEP_PAYLOADS = {
    # json.loads copes at 2000; redaction and secret stripping overflow.
    "json-2000": "[" * _DEEP + "]" * _DEEP,
    # Past json's own C depth limit, the parser itself raises RecursionError.
    "json-10000": "[" * 10000 + "]" * 10000,
    "yaml-block-2000": "a:\n"
    + "".join(" " * (i + 1) + "b:\n" for i in range(_DEEP))
    + " " * (_DEEP + 2)
    + "c",
    "yaml-flow-2000": "x: " + "{a: " * _DEEP + "1" + "}" * _DEEP,
}


@pytest.mark.parametrize("payload", _DEEP_PAYLOADS.values(), ids=_DEEP_PAYLOADS)
@pytest.mark.parametrize(
    "loader",
    [yaml.SafeLoader] + ([yaml.CSafeLoader] if yaml.__with_libyaml__ else []),
    ids=lambda loader: loader.__name__,
)
def test_deeply_nested_result_maps_nothing_and_reaches_the_agent_unchanged(
    monkeypatch, tmp_path, loader, payload
):
    # A RecursionError (or MemoryError) while parsing or walking a mapped
    # result is a malformed result: no graph writes, the call is still
    # recorded, and the agent's result object is returned untouched.
    monkeypatch.setattr(mapper_module, "_LOADER", loader)
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    result = SimpleNamespace(
        structured_content=None, content=[SimpleNamespace(text=payload)]
    )

    async def call_next(context):
        return result

    runtime.recorder.router.register("kubernetes", ["pods_list"], "kubernetes")
    try:
        # _capture has no blanket except: it must handle the depth itself.
        asyncio.run(runtime.recorder._capture(_fake_context("kubernetes_pods_list"), result))
        returned = asyncio.run(
            runtime.recorder.on_call_tool(
                _fake_context("kubernetes_pods_list"), call_next
            )
        )
        assert returned is result
        assert result.content[0].text == payload
        assert [call.exposed_name for call in runtime.recorder.calls] == [
            "kubernetes_pods_list"
        ] * 2
        assert counts(runtime) == (0, 0)
    finally:
        runtime.close()
