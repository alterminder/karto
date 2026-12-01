"""Read-only Loki log queries through the proxy: reviewed classification,
bounding, redaction on every channel, metadata-only evidence, fix_scope
restriction and failed-read accounting (the pods_log treatment, PR #96)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import yaml
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from karto.config import build_runtime
from karto.mapper import load_mappings
from karto.policy import OUTSIDE_FIX_SCOPE, READ, classify
from karto.proxy import (
    LOKI_LOGS_DEFAULT_LIMIT,
    LOKI_LOGS_MAX_LIMIT,
    CallRecorder,
)
from karto.redact import register_secret
from karto.tool_routing import RegisterTools

ROOT = Path(__file__).resolve().parents[1]
FAKE_FIXTURE_SECRET = "sk_test_payments_fake_secret_0123456789"
GH_TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
LOGQL = '{namespace="shop", pod="payments-9a1b"}'
FORBIDDEN = (
    FAKE_FIXTURE_SECRET,
    "MemoryError",
    "unbounded invoice cache",
    "settlement batch #4821",
    "replaying pending settlement queue",
)


def _run(runtime, fn):
    async def scenario():
        async with Client(runtime.proxy) as client:
            return await fn(client)

    return asyncio.run(scenario())


def _config_with_repo(tmp_path: Path, *, repository: str = "demo/shop") -> Path:
    data = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    data["mappings"] = str(ROOT / "mappings")
    data["evidence_root"] = str(tmp_path / "evidence")
    data["repository"] = repository
    for upstream in data["upstreams"].values():
        upstream["env"] = list(upstream.get("env") or []) + [
            "KARTO_STUB_WRITE_LOG",
            "KARTO_STUB_CALL_LOG",
        ]
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


# -- classification ---------------------------------------------------------


def test_loki_reads_are_reviewed_reads():
    grafana = load_mappings(ROOT / "mappings").servers["grafana"]
    for tool in (
        "query_loki_logs", "query_loki_patterns", "query_loki_stats",
        "list_loki_label_names", "list_loki_label_values", "analyze_loki_labels",
    ):
        assert tool in grafana.read_tools
        assert classify(grafana, tool, None) == READ
        assert classify(grafana, tool, {"readOnlyHint": False}) == READ


# -- fixture reads, redaction, metadata-only evidence ------------------------


def test_loki_logs_redacted_and_never_written_to_ledger_or_graph(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            await client.call_tool("kubernetes_pods_list", {})
            res = await client.call_tool(
                "grafana_query_loki_logs",
                {"datasourceUid": "loki", "logql": LOGQL, "limit": 50,
                 "startRfc3339": "2026-11-15T09:50:00Z",
                 "endRfc3339": "2026-11-15T10:07:00Z"},
            )
            keys = runtime.graph.node_keys("LokiLog")
            path = (
                await client.call_tool(
                    "graph_path",
                    {"start": f"LokiLog:{keys[0]}", "end_type": "ImageTag",
                     "question": "Why does payments keep restarting?"},
                )
            ).structured_content
            rows = runtime.graph.db.execute(
                "MATCH (n:LokiLog) RETURN properties(n) AS p"
            ).fetchall()
            return res, path, rows

        res, path, rows = _run(runtime, scenario)
    finally:
        runtime.close()

    text = res.content[0].text
    assert FAKE_FIXTURE_SECRET not in text
    assert "[REDACTED]" in text
    assert "MemoryError" in text and "exit 137" in text
    # Explicit limit <= max: no notice, and the JSON payload parses.
    assert "karto:" not in text
    payload = json.loads(text)
    assert payload["metadata"]["linesReturned"] == len(payload["data"]) == 14
    # Labels/structured channels are dropped: only line + timestamp remain.
    assert all(set(entry) <= {"line", "timestamp"} for entry in payload["data"])
    assert res.structured_content is None
    assert set(res.meta or {}) <= {"io.modelcontextprotocol/serverInfo"}

    [node] = rows
    props = node["p"]
    assert props["query_sha256"] == hashlib.sha256(LOGQL.encode()).hexdigest()
    assert props["line_count"] == 14
    assert props["byte_count"] > 0
    assert props["call_id"] == props["key"]
    assert props["startRfc3339"] == "2026-11-15T09:50:00Z"
    assert props["endRfc3339"] == "2026-11-15T10:07:00Z"
    assert props["first_timestamp"] == "2026-11-15T09:58:12Z"
    assert props["last_timestamp"] == "2026-11-15T10:06:25Z"
    assert props["time"] == props["last_timestamp"]
    assert props["time_meaning"] == "last_log_at"
    assert props["namespace"] == "shop" and props["pod"] == "payments-9a1b"
    assert path["found"] is True
    assert [n["type"] for n in path["nodes"]] == ["LokiLog", "Pod", "ImageTag"]
    assert path["edges"][0]["type"] == "LOGS_OF"
    # The raw query text is never kept: only its hash.
    assert LOGQL not in json.dumps(props)

    # Nothing of the log text or the query in recent_results or ANY ledger
    # file. The recent_results check decodes every string value first, so
    # json.dumps quote-escaping cannot hide a leak.
    forbidden = FORBIDDEN + (LOGQL,)
    samples = list(runtime.recent_results)
    assert not any(s["tool"] in ("query_loki_logs", "pods_log") for s in samples)
    decoded = json.dumps(samples)
    for _ in range(3):
        decoded = decoded.encode("utf-8").decode("unicode_escape")
    assert not any(marker in decoded for marker in forbidden)
    for file in runtime.ledger.directory.rglob("*"):
        if not file.is_file():
            continue
        raw = file.read_bytes()
        for marker in forbidden:
            assert marker.encode("utf-8") not in raw, f"{marker!r} leaked into {file.name}"


# -- limit capping, truncation, structured channels, secret scrubbing --------


def test_loki_limit_capping_truncation_and_secret_patterns():
    seen_args: list[dict] = []
    registered = "my-custom-registered-loki-secret-999"
    register_secret(registered)

    upstream = FastMCP("grafana-custom")

    @upstream.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def query_loki_logs(
        datasourceUid: str,
        logql: str,
        limit: int = 10,
        direction: str = "",
        startRfc3339: str = "",
        endRfc3339: str = "",
        queryType: str = "",
        stepSeconds: int = 0,
        format: str = "",
    ) -> CallToolResult:
        seen_args.append({"limit": limit, "direction": direction, "logql": logql})
        if "noisy" in logql:
            # Deliberately ignore `limit` and emit more lines than requested.
            entries = [
                {"timestamp": f"2026-11-15T10:00:{i % 60:02d}Z", "line": f"line-{i}",
                 "labels": {"pod": "noisy"}}
                for i in range(LOKI_LOGS_MAX_LIMIT + 50)
            ]
            return CallToolResult(content=[TextContent(
                type="text", text=json.dumps({"data": entries})
            )])
        if "secrets" in logql:
            entries = [
                {"timestamp": "2026-11-15T10:00:01Z", "line": f"token={GH_TOKEN}",
                 "labels": {"pod": "secrets"}},
                {"timestamp": "2026-11-15T10:00:02Z", "line": f"aws={AWS_KEY}",
                 "labels": {"pod": "secrets"}},
                {"timestamp": "2026-11-15T10:00:03Z", "line": f"custom={registered}",
                 "labels": {"pod": "secrets"},
                 "structuredMetadata": {"token": GH_TOKEN}, "parsed": {"k": AWS_KEY}},
            ]
            # Duplicate the logs into structuredContent, plant a token in a
            # dict KEY and in meta: the text-only contract must drop them all.
            return CallToolResult(
                content=[TextContent(type="text", text=json.dumps({
                    "data": entries, "hints": {"summary": f"leak {GH_TOKEN}"},
                }))],
                structuredContent={"data": entries, GH_TOKEN: {"token": GH_TOKEN}},
                meta={"trace": GH_TOKEN, GH_TOKEN: "x"},
            )
        if "err-secret" in logql:
            body = "\n".join(f"err-line-{i} token={GH_TOKEN}" for i in range(5))
            return CallToolResult(
                content=[TextContent(type="text", text=body)],
                structuredContent={"logs": body, GH_TOKEN: GH_TOKEN},
                meta={"trace": GH_TOKEN},
                isError=True,
            )
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({"data": []}))])

    recorded: list = []
    recorder = CallRecorder(("grafana",), processor=recorded.append, retain_results=False)
    proxy = FastMCP("test-proxy")
    mounted = create_proxy(upstream, mode="auto")
    mounted.add_transform(RegisterTools(recorder.router, "grafana", "grafana"))
    proxy.mount(mounted, namespace="grafana")
    proxy.add_middleware(recorder)
    recorder.server = proxy

    async def scenario():
        async with Client(proxy) as client:
            big = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="noisy"}', "limit": 5000,
            })
            zero = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="empty"}', "limit": 0,
            })
            negative = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="empty"}', "limit": -5,
            })
            missing = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="empty"}',
            })
            bad_bool = None
            try:
                await client.call_tool("grafana_query_loki_logs", {
                    "datasourceUid": "loki", "logql": '{pod="empty"}', "limit": True,
                })
            except ToolError as exc:
                bad_bool = str(exc)
            sec = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="secrets"}', "limit": 10,
            })
            err = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="err-secret"}', "limit": 2,
            }, raise_on_error=False)
            forward = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="noisy"}',
                "limit": LOKI_LOGS_MAX_LIMIT, "direction": "forward",
            })
            return big, zero, negative, missing, bad_bool, sec, err, forward

    big, zero, negative, missing, bad_bool, sec, err, forward = asyncio.run(scenario())

    # Upstream received capped/defaulted limits.
    assert seen_args[0]["limit"] == LOKI_LOGS_MAX_LIMIT
    assert seen_args[1]["limit"] == LOKI_LOGS_DEFAULT_LIMIT
    assert seen_args[2]["limit"] == LOKI_LOGS_DEFAULT_LIMIT
    assert seen_args[3]["limit"] == LOKI_LOGS_DEFAULT_LIMIT

    big_text = big.content[0].text
    assert f"limit capped at {LOKI_LOGS_MAX_LIMIT} lines" in big_text.splitlines()[0]
    assert f"truncated to {LOKI_LOGS_MAX_LIMIT} lines" in big_text.splitlines()[0]
    big_payload = json.loads(big_text.split("\n", 1)[1])
    assert len(big_payload["data"]) == LOKI_LOGS_MAX_LIMIT
    # Backward (default): newest entries kept, oldest dropped.
    assert big_payload["data"][0]["line"] == "line-0"
    assert "line-1049" not in big_text
    forward_payload = json.loads(forward.content[0].text.split("\n", 1)[1])
    assert len(forward_payload["data"]) == LOKI_LOGS_MAX_LIMIT
    assert forward_payload["data"][-1]["line"] == "line-1049"

    for res in (zero, negative, missing):
        assert f"limit defaulted to {LOKI_LOGS_DEFAULT_LIMIT} lines" in res.content[0].text
    assert bad_bool is not None and "limit must be an integer" in bad_bool

    sec_text = sec.content[0].text
    for secret in (GH_TOKEN, AWS_KEY, registered):
        assert secret not in sec_text
    assert sec_text.count("[REDACTED]") == 3
    assert sec.structured_content is None
    assert set(sec.meta or {}) <= {"io.modelcontextprotocol/serverInfo"}
    sec_payload = json.loads(sec_text)
    assert all(set(entry) <= {"line", "timestamp"} for entry in sec_payload["data"])
    assert "hints" not in sec_payload

    assert err.is_error is True
    err_text = err.content[0].text
    assert GH_TOKEN not in err_text and "[REDACTED]" in err_text
    assert "truncated to last 2 lines" in err_text
    assert "err-line-0" not in err_text and "err-line-4" in err_text
    assert err.structured_content is None
    assert set(err.meta or {}) <= {"io.modelcontextprotocol/serverInfo"}

    # Processor saw every completed call (error accounting included), with
    # metadata only for successful log reads and no text/result for errors.
    assert len(recorded) == 7
    assert all(r.text is None for r in recorded)
    assert recorded[0].result["line_count"] == LOKI_LOGS_MAX_LIMIT
    assert recorded[1].result["line_count"] == 0
    assert recorded[5].upstream_error is True
    assert recorded[5].result is None and recorded[5].text is None


def test_loki_metric_query_passes_through_without_log_treatment(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            return await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki",
                "logql": 'count_over_time({namespace="shop", pod="payments-9a1b"}[5m])',
                "queryType": "instant",
            })

        res = _run(runtime, scenario)
        assert runtime.graph.node_keys("LokiLog") == []
    finally:
        runtime.close()
    payload = json.loads(res.content[0].text.split("\n", 1)[1])
    assert payload["data"][0]["value"] == 14.0
    assert "limit defaulted to" in res.content[0].text


def test_loki_patterns_are_redacted_and_unmapped(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            return await client.call_tool("grafana_query_loki_patterns", {
                "datasourceUid": "loki", "logql": LOGQL,
            })

        res = _run(runtime, scenario)
        assert runtime.graph.node_keys("LokiLog") == []
    finally:
        runtime.close()
    text = res.content[0].text
    assert FAKE_FIXTURE_SECRET not in text and "[REDACTED]" in text
    assert "MemoryError" in text  # pattern structure survives redaction
    for file in runtime.ledger.directory.rglob("*"):
        if file.is_file():
            assert FAKE_FIXTURE_SECRET.encode() not in file.read_bytes()


def test_loki_label_and_stats_tools_pass_through_unchanged(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            names = await client.call_tool(
                "grafana_list_loki_label_names", {"datasourceUid": "loki"}
            )
            values = await client.call_tool(
                "grafana_list_loki_label_values",
                {"datasourceUid": "loki", "labelName": "pod"},
            )
            stats = await client.call_tool(
                "grafana_query_loki_stats", {"datasourceUid": "loki", "logql": LOGQL}
            )
            return names, values, stats

        names, values, stats = _run(runtime, scenario)
        assert runtime.graph.node_keys("LokiLog") == []
    finally:
        runtime.close()
    assert json.loads(names.content[0].text) == ["app", "container", "namespace", "pod"]
    assert json.loads(values.content[0].text) == ["checkout-7f9c", "payments-9a1b"]
    assert json.loads(stats.content[0].text)["entries"] == 14
    assert all("karto:" not in r.content[0].text for r in (names, values, stats))


# -- failed reads keep their evidence accounting -----------------------------


def test_failed_loki_read_keeps_call_accounting_without_mapping(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            res = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "missing-datasource", "logql": LOGQL,
            }, raise_on_error=False)
            return res, runtime.graph.node_keys("LokiLog")

        result, loki_keys = _run(runtime, scenario)
    finally:
        runtime.close()
    assert result.is_error is True
    assert loki_keys == []
    checked = json.loads((runtime.ledger.directory / "checked.json").read_text())
    assert checked["tool_calls"] == [
        {"server": "grafana", "tool": "query_loki_logs", "count": 1}
    ]
    assert checked["timing"]["call_count"] == 1
    assert list(runtime.recent_results) == []


# -- fix_scope restriction --------------------------------------------------


def test_fix_scope_allows_loki_only_for_on_path_pods(tmp_path, monkeypatch):
    calls_log = tmp_path / "calls.log"
    monkeypatch.setenv("KARTO_STUB_CALL_LOG", str(calls_log))
    monkeypatch.setenv("KARTO_STUB_WRITE_LOG", str(tmp_path / "writes.log"))

    runtime = build_runtime(_config_with_repo(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await client.call_tool("github_pull_request_read", {
                "method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42,
            })
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool("grafana_alerting_rules_read", {
                "operation": "get", "rule_uid": "checkout-high-5xx",
            })
            # A successful Loki read binds the datasource for the scope.
            await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki",
                "logql": '{namespace="shop", pod="checkout-7f9c"}',
            })
            await client.call_tool("graph_path", {
                "start": "Alert:CheckoutHigh5xx/shop/checkout-7f9c", "end_type": "PullRequest",
            })
            scope = (await client.call_tool("fix_scope", {})).structured_content

            ok = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki",
                "logql": '{namespace="shop", pod="checkout-7f9c"} |= "ERROR"',
                "limit": 25,
            })
            before = calls_log.read_text().splitlines()

            refusals = []
            for logql in (
                # Off-path Pod
                '{namespace="shop", pod="payments-9a1b"}',
                # Wrong namespace
                '{namespace="staging", pod="checkout-7f9c"}',
                # Missing pod binding
                '{namespace="shop"}',
                # Missing namespace binding
                '{pod="checkout-7f9c"}',
                # Regex matcher: not provably exact
                '{namespace="shop", pod=~"checkout-.*"}',
                # Negative matcher
                '{namespace="shop", pod!="other"}',
                # Extra label is fine only when both required ones bind exactly;
                # a duplicated label is refused.
                '{namespace="shop", pod="checkout-7f9c", pod="payments-9a1b"}',
                # Not a selector at all
                'checkout-7f9c',
            ):
                try:
                    await client.call_tool("grafana_query_loki_logs", {
                        "datasourceUid": "loki", "logql": logql,
                    })
                    refusals.append(None)
                except ToolError as exc:
                    refusals.append(str(exc))
            # Unknown argument names are refused too.
            try:
                await client.call_tool("grafana_query_loki_logs", {
                    "datasourceUid": "loki",
                    "logql": '{namespace="shop", pod="checkout-7f9c"}',
                    "cluster": "other",
                })
                refusals.append(None)
            except ToolError as exc:
                refusals.append(str(exc))
            # Another datasource (other cluster/env, same-named pods) is
            # refused: only the datasource seen on a past Loki read binds.
            try:
                await client.call_tool("grafana_query_loki_logs", {
                    "datasourceUid": "loki-other-cluster",
                    "logql": '{namespace="shop", pod="checkout-7f9c"}',
                })
                refusals.append(None)
            except ToolError as exc:
                refusals.append(str(exc))
            after = calls_log.read_text().splitlines()
            return scope, ok, refusals, before, after

        scope, ok, refusals, before, after = _run(runtime, scenario)
    finally:
        runtime.close()

    allowed = {(e["server"], e["tool"]): e["args"] for e in scope["allowed_reads"]}
    assert 'namespace="shop"' in allowed[("grafana", "query_loki_logs")]["logql"]
    assert 'pod="checkout-7f9c"' in allowed[("grafana", "query_loki_logs")]["logql"]
    assert "TypeError in round_tax" in ok.content[0].text
    assert FAKE_FIXTURE_SECRET not in ok.content[0].text
    assert all(msg and "outside the active fix scope" in msg for msg in refusals)
    assert None not in refusals
    # None of the refused calls reached the upstream stub.
    assert after == before
    policy_records = [
        json.loads(line)
        for line in (runtime.ledger.directory / "policy.jsonl").read_text().splitlines()
    ]
    refused = [
        r for r in policy_records
        if r.get("record") == "write_refused" and r.get("tool") == "query_loki_logs"
    ]
    assert len(refused) == 10
    assert all(r["reason_class"] == OUTSIDE_FIX_SCOPE for r in refused)


def test_fix_scope_loki_selector_with_extra_labels_and_filters_passes(tmp_path):
    runtime = build_runtime(_config_with_repo(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await client.call_tool("github_pull_request_read", {
                "method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42,
            })
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool("grafana_alerting_rules_read", {
                "operation": "get", "rule_uid": "checkout-high-5xx",
            })
            await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki",
                "logql": '{namespace="shop", pod="checkout-7f9c"}',
            })
            await client.call_tool("graph_path", {
                "start": "Alert:CheckoutHigh5xx/shop/checkout-7f9c", "end_type": "PullRequest",
            })
            await client.call_tool("fix_scope", {})
            return await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki",
                "logql": '{pod="checkout-7f9c", namespace="shop", container="checkout"} | json | level="error"',
            })

        res = _run(runtime, scenario)
    finally:
        runtime.close()
    assert "TypeError in round_tax" in res.content[0].text


# -- PR #99 review regressions ----------------------------------------------


def _loki_test_proxy(upstream_tool, *, loki_servers=("grafana",)):
    """A minimal proxy with one custom query_loki_logs upstream."""
    upstream = FastMCP("grafana-custom")
    upstream.tool(annotations=ToolAnnotations(readOnlyHint=True))(upstream_tool)
    recorded: list = []
    recorder = CallRecorder(
        ("grafana",), processor=recorded.append, retain_results=False,
        loki_log_servers=loki_servers,
    )
    proxy = FastMCP("test-proxy")
    mounted = create_proxy(upstream, mode="auto")
    mounted.add_transform(RegisterTools(recorder.router, "grafana", "grafana"))
    proxy.mount(mounted, namespace="grafana")
    proxy.add_middleware(recorder)
    recorder.server = proxy
    return proxy, recorded


def test_line_filter_rate_does_not_bypass_bounding_or_truncation():
    """Finding 1: |= "rate(" is a log query, not a metric query. The limit is
    always validated/capped, entries are truncated, and errors never keep
    everything through a lines[-0:] slice."""
    seen_args: list[dict] = []

    def query_loki_logs(datasourceUid: str, logql: str, limit: int = 10,
                        format: str = "") -> CallToolResult:
        seen_args.append({"limit": limit, "logql": logql})
        if "err" in logql:
            body = "\n".join(f"err-line-{i}" for i in range(LOKI_LOGS_MAX_LIMIT + 50))
            return CallToolResult(content=[TextContent(type="text", text=body)], isError=True)
        entries = [
            {"timestamp": "2026-11-15T10:00:00Z", "line": f"line-{i} rate(x)"}
            for i in range(LOKI_LOGS_MAX_LIMIT + 50)
        ]
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({"data": entries}))])

    proxy, recorded = _loki_test_proxy(query_loki_logs)
    logql = '{pod="noisy"} |= "rate("'

    async def scenario():
        async with Client(proxy) as client:
            big = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": logql, "limit": 5000,
            })
            err = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="err"} |= "sum("',
            }, raise_on_error=False)
            return big, err

    big, err = asyncio.run(scenario())
    assert seen_args[0]["limit"] == LOKI_LOGS_MAX_LIMIT  # capped, not untouched
    payload = json.loads(big.content[0].text.split("\n", 1)[1])
    assert len(payload["data"]) == LOKI_LOGS_MAX_LIMIT
    assert f"truncated to {LOKI_LOGS_MAX_LIMIT} lines" in big.content[0].text
    assert err.is_error is True
    err_lines = err.content[0].text.splitlines()
    assert len(err_lines) == LOKI_LOGS_DEFAULT_LIMIT + 1  # notice + capped lines
    assert "err-line-0" not in err.content[0].text
    assert recorded[0].result["line_count"] == LOKI_LOGS_MAX_LIMIT


def test_compact_format_is_pinned_to_full_and_fallback_is_size_capped():
    """Finding 2: format=compact/loki is refused; the proxy pins full, and a
    non-list fallback payload is capped by size as well as by lines."""
    seen_args: list[dict] = []

    def query_loki_logs(datasourceUid: str, logql: str, limit: int = 10,
                        format: str = "") -> CallToolResult:
        seen_args.append({"format": format})
        if "compact" in logql:
            # A compact payload: one huge line with labels intact, no data list.
            blob = json.dumps({"logs": [{"line": f"x{i} token={GH_TOKEN}", "labels": {"pod": "p"}}
                                        for i in range(30000)]})
            return CallToolResult(content=[TextContent(type="text", text=blob)])
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({"data": []}))])

    proxy, _ = _loki_test_proxy(query_loki_logs)

    async def scenario():
        async with Client(proxy) as client:
            refused = None
            try:
                await client.call_tool("grafana_query_loki_logs", {
                    "datasourceUid": "loki", "logql": '{pod="p"}', "format": "compact",
                })
            except ToolError as exc:
                refused = str(exc)
            ok = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="p"}',
            })
            blob = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="compact"}',
            })
            return refused, ok, blob

    refused, ok, blob = asyncio.run(scenario())
    assert refused is not None and "full" in refused
    assert seen_args[0]["format"] == "full"  # omitted format is pinned upstream
    assert json.loads(ok.content[0].text.split("\n", 1)[1])["data"] == []
    text = blob.content[0].text
    assert "truncated by size" in text
    assert len(text.encode("utf-8")) < 1100 * 1024
    assert GH_TOKEN not in text and "[REDACTED]" in text
    # And fix_scope no longer advertises format as a settable argument.
    from karto.fix_scope import READ_ARGUMENTS
    assert "format" not in READ_ARGUMENTS["query_loki_logs"]


def test_unvalidated_timestamps_samples_and_totalcount_are_dropped():
    """Finding 3: a GH token in an entry timestamp, a metric sample's
    timestamp/value/values, or a pattern totalCount never passes through;
    valid RFC3339/Unix-ns timestamps convert to UTC RFC3339."""

    def query_loki_logs(datasourceUid: str, logql: str, limit: int = 10,
                        format: str = "") -> CallToolResult:
        if "metric" in logql:
            return CallToolResult(content=[TextContent(type="text", text=json.dumps({"data": [
                {"timestamp": GH_TOKEN, "value": f"token={GH_TOKEN}", "labels": {}},
                {"timestamp": 1763200800000000000, "value": 3.5},
                {"timestamp": "2026-11-15T12:00:00+02:00",
                 "values": [[1763200800, "1"], [1763200860, GH_TOKEN]]},
            ]}))])
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({"data": [
            {"timestamp": GH_TOKEN, "line": "a"},
            {"timestamp": 1763200800000000000, "line": "b"},
            {"timestamp": "not-a-time", "line": "c"},
        ]}))])

    proxy, recorded = _loki_test_proxy(query_loki_logs)

    async def scenario():
        async with Client(proxy) as client:
            logs = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": '{pod="p"}',
            })
            metric = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": 'count_over_time({pod="metric"}[5m])',
            })
            return logs, metric

    logs, metric = asyncio.run(scenario())
    logs_text = logs.content[0].text
    assert GH_TOKEN not in logs_text and "not-a-time" not in logs_text
    entries = json.loads(logs_text.split("\n", 1)[1])["data"]
    assert entries[0] == {"line": "a"}  # token timestamp dropped, no raw fallback
    assert entries[1]["timestamp"] == "2025-11-15T10:00:00Z"  # Unix ns -> UTC
    assert entries[2] == {"line": "c"}
    meta = recorded[0].result
    assert meta["first_timestamp"] == meta["last_timestamp"] == "2025-11-15T10:00:00Z"
    metric_text = metric.content[0].text.split("\n", 1)[-1]
    assert GH_TOKEN not in metric_text
    samples = json.loads(metric_text)["data"]
    assert samples == [
        {"timestamp": "2025-11-15T10:00:00Z", "value": 3.5},
        {"timestamp": "2026-11-15T10:00:00Z", "values": [[1763200800, "1"]]},
    ]


def test_pattern_totalcount_must_be_a_non_bool_int():
    """Finding 3 (patterns): totalCount is kept only as a non-bool int."""
    from karto.proxy import _sanitize_loki_patterns_result

    payload = [
        {"pattern": "ok <_>", "totalCount": 2},
        {"pattern": "bool <_>", "totalCount": True},
        {"pattern": "text <_>", "totalCount": GH_TOKEN},
        {"pattern": "float <_>", "totalCount": 1.5},
    ]
    result = _sanitize_loki_patterns_result(
        CallToolResult(content=[TextContent(type="text", text=json.dumps(payload))]),
        LOKI_LOGS_MAX_LIMIT, None,
    )
    kept = json.loads(result.content[0].text)
    assert kept[0]["totalCount"] == 2
    assert all("totalCount" not in item for item in kept[1:])
    assert GH_TOKEN not in result.content[0].text


def test_fix_scope_refuses_second_selector_operators_and_format_stages(tmp_path):
    """Finding 4: after the leading {...}, only safe line-filter/parser
    stages pass; a second selector after or, label_format/line_format and
    an unbound datasourceUid are refused."""
    runtime = build_runtime(_config_with_repo(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await client.call_tool("github_pull_request_read", {
                "method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42,
            })
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool("grafana_alerting_rules_read", {
                "operation": "get", "rule_uid": "checkout-high-5xx",
            })
            await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki",
                "logql": '{namespace="shop", pod="checkout-7f9c"}',
            })
            await client.call_tool("graph_path", {
                "start": "Alert:CheckoutHigh5xx/shop/checkout-7f9c", "end_type": "PullRequest",
            })
            await client.call_tool("fix_scope", {})
            refusals = []
            for logql in (
                '{namespace="shop", pod="checkout-7f9c"} or {namespace="shop", pod="payments-9a1b"}',
                '{namespace="shop", pod="checkout-7f9c"} | label_format level="error"',
                '{namespace="shop", pod="checkout-7f9c"} | line_format "{{.message}}"',
                '{namespace="shop", pod="checkout-7f9c"} |= "rate(" | unwrap duration',
                'sum(rate({namespace="shop", pod="checkout-7f9c"}[5m]))',
            ):
                try:
                    await client.call_tool("grafana_query_loki_logs", {
                        "datasourceUid": "loki", "logql": logql,
                    })
                    refusals.append(None)
                except ToolError as exc:
                    refusals.append(str(exc))
            # format is no longer a settable fix-scope argument.
            try:
                await client.call_tool("grafana_query_loki_logs", {
                    "datasourceUid": "loki",
                    "logql": '{namespace="shop", pod="checkout-7f9c"}',
                    "format": "compact",
                })
                refusals.append(None)
            except ToolError as exc:
                refusals.append(str(exc))
            # A safe line filter mentioning rate( still passes.
            ok = await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki",
                "logql": '{namespace="shop", pod="checkout-7f9c"} |= "rate("',
            })
            return refusals, ok

        refusals, ok = _run(runtime, scenario)
    finally:
        runtime.close()
    assert None not in refusals
    assert all("outside the active fix scope" in msg for msg in refusals)
    assert "TypeError in round_tax" in ok.content[0].text


def test_log_read_arguments_never_reach_recent_results(tmp_path):
    """Finding 5: log reads (pods_log, query_loki_logs) keep no
    recent_results sample, so raw logql/pod selectors never reach the
    draft_mapping replay. Assertions decode the recorded values."""
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool("grafana_query_loki_logs", {
                "datasourceUid": "loki", "logql": LOGQL,
            })
            await client.call_tool("kubernetes_pods_log", {
                "namespace": "shop", "name": "payments-9a1b", "previous": True,
            })
            await client.call_tool("grafana_query_loki_patterns", {
                "datasourceUid": "loki", "logql": LOGQL,
            })
            # A non-log read still records a sample.
            await client.call_tool("github_pull_request_read", {
                "method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42,
            })

        _run(runtime, scenario)
        samples = list(runtime.recent_results)
        assert all(
            s["tool"] not in ("pods_log", "query_loki_logs", "query_loki_patterns")
            for s in samples
        )
        assert "pull_request_read" in [s["tool"] for s in samples]
        # Decoded values, not the json.dumps-escaped form.
        decoded_args = [
            value for s in samples for value in s["args"].values()
            if isinstance(value, str)
        ]
        assert LOGQL not in decoded_args
        assert all("payments-9a1b" not in value for value in decoded_args)
        # The metadata-only mapping still happened for the Loki read.
        assert runtime.graph.node_keys("LokiLog")
        assert runtime.graph.node_keys("PodLog")
    finally:
        runtime.close()


def test_loki_log_servers_come_from_the_mapping_producer(tmp_path):
    """Finding 7: the runtime passes the mapping's LokiLog producer to the
    recorder, not a hard-coded "grafana"."""
    data = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    data["mappings"] = str(ROOT / "mappings")
    data["evidence_root"] = str(tmp_path / "evidence")
    # Rename the grafana upstream: the producer follows the mapping's server.
    data["upstreams"]["observability"] = data["upstreams"].pop("grafana")
    data["upstreams"]["observability"]["prefix"] = "observability"
    mappings_dir = tmp_path / "mappings"
    mappings_dir.mkdir()
    for file in (ROOT / "mappings").glob("*.yaml"):
        text = file.read_text(encoding="utf-8")
        if file.name == "grafana.yaml":
            text = text.replace("server: grafana", "server: observability")
        (mappings_dir / file.name).write_text(text, encoding="utf-8")
    data["mappings"] = str(mappings_dir)
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    runtime = build_runtime(path, evidence_root=tmp_path / "evidence")
    try:
        assert runtime.recorder.loki_log_servers == frozenset({"observability"})

        async def scenario(client):
            return await client.call_tool("observability_query_loki_logs", {
                "datasourceUid": "loki", "logql": LOGQL, "limit": 5000,
            })

        res = _run(runtime, scenario)
        # The renamed server's log reads are bounded and redacted too.
        assert f"limit capped at {LOKI_LOGS_MAX_LIMIT}" in res.content[0].text
        assert FAKE_FIXTURE_SECRET not in res.content[0].text
        assert runtime.graph.node_keys("LokiLog")
    finally:
        runtime.close()
