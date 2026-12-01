"""Read-only pod logs through the proxy: policy, bounding, redaction,
metadata-only evidence, and fix_scope restriction."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from karto.cli import main as cli_main
from karto.config import build_runtime
from karto.demo import Demo
from karto.mapper import load_mappings
from karto.policy import OUTSIDE_FIX_SCOPE, READ, classify
from karto.proxy import (
    POD_LOGS_DEFAULT_TAIL,
    POD_LOGS_MAX_TAIL,
    CallRecorder,
    build_proxy,
)
from karto.redact import register_secret

ROOT = Path(__file__).resolve().parents[1]
FAKE_FIXTURE_SECRET = "sk_test_payments_fake_secret_0123456789"
GH_TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"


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


def test_pods_log_is_always_classified_as_read():
    kubernetes = load_mappings(ROOT / "mappings").servers["kubernetes"]
    assert "pods_log" in kubernetes.read_tools
    assert "pods_log" not in kubernetes.write_tools
    assert classify(kubernetes, "pods_log", {"readOnlyHint": True}) == READ
    assert classify(kubernetes, "pods_log", None) == READ
    assert classify(kubernetes, "pods_log", {"readOnlyHint": False}) == READ


# -- fixture reads, previous=true, redaction, metadata-only ledger ----------


def test_previous_logs_redacted_and_never_written_to_ledger_or_graph(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            await client.call_tool("kubernetes_pods_list", {})
            prev = await client.call_tool(
                "kubernetes_pods_log",
                {
                    "namespace": "shop",
                    "name": "payments-9a1b",
                    "container": "payments",
                    "previous": True,
                },
            )
            curr = await client.call_tool(
                "kubernetes_pods_log",
                {
                    "namespace": "shop",
                    "name": "payments-9a1b",
                    "container": "payments",
                    "previous": False,
                    "tail": 50,
                },
            )
            # Trigger graph_path from the PodLog node to ImageTag so a path file
            # containing PodLog is exported to the ledger.
            log_keys = runtime.graph.node_keys("PodLog")
            path = (
                await client.call_tool(
                    "graph_path",
                    {
                        "start": f"PodLog:{log_keys[0]}",
                        "end_type": "ImageTag",
                        "question": "Why does payments keep restarting?",
                    },
                )
            ).structured_content
            return prev, curr, path

        prev, curr, path = _run(runtime, scenario)
    finally:
        runtime.close()

    prev_text = prev.content[0].text
    curr_text = curr.content[0].text

    # Default tail applied & reported when omitted; explicit <= max has no note.
    assert f"tail defaulted to {POD_LOGS_DEFAULT_TAIL} lines (max {POD_LOGS_MAX_TAIL})" in prev_text
    assert "karto: tail" not in curr_text

    # previous=True serves the OOM-killed container's lines; previous=False serves restart 7.
    assert "MemoryError" in prev_text
    assert "exit 137" in prev_text
    assert "restart=7" in curr_text
    assert "MemoryError" not in curr_text

    # Fake secret is redacted in BOTH responses returned to the agent.
    assert FAKE_FIXTURE_SECRET not in prev_text
    assert FAKE_FIXTURE_SECRET not in curr_text
    assert "[REDACTED]" in prev_text
    assert "[REDACTED]" in curr_text

    # Graph has two PodLog nodes linked via LOGS_OF to Pod:shop/payments-9a1b.
    assert path["found"] is True
    assert [n["type"] for n in path["nodes"]] == ["PodLog", "Pod", "ImageTag"]
    assert path["edges"][0]["type"] == "LOGS_OF"

    pod_log_node = path["nodes"][0]
    props = pod_log_node["props"]
    assert props["pod"] == "payments-9a1b"
    assert props["namespace"] == "shop"
    assert props["container"] == "payments"
    assert props["previous"] in (True, False)
    assert props["line_count"] in (4, 7)
    assert props["byte_count"] > 0
    assert props["call_id"] == pod_log_node["key"]
    assert "first_timestamp" in props and "last_timestamp" in props
    assert pod_log_node["time"] == props["last_timestamp"]
    assert pod_log_node["time_meaning"] == "last_log_at"

    # Nothing of the log text (neither OOM lines nor fake secret) in graph,
    # recent_results, or ANY file in the evidence ledger directory.
    forbidden = (
        FAKE_FIXTURE_SECRET,
        "MemoryError",
        "unbounded invoice cache",
        "settlement batch #4821",
        "replaying pending settlement queue",
    )
    assert not any(
        marker in json.dumps(list(runtime.recent_results))
        for marker in forbidden
    )
    ledger_dir = runtime.ledger.directory
    files = list(ledger_dir.rglob("*"))
    assert any(p.name == "answers.jsonl" for p in files)
    assert any(p.name == "calls.jsonl" for p in files)
    assert any(p.name.startswith("path_") and p.suffix == ".rl" for p in files)
    for file in files:
        if not file.is_file():
            continue
        raw = file.read_bytes()
        for marker in forbidden:
            assert marker.encode("utf-8") not in raw, f"{marker!r} leaked into {file.name}"


def test_pod_log_text_absent_from_every_evidence_output(tmp_path):
    """After pods_log AND query_loki_logs reads, EVERY promised output stays
    free of log text: ledger files (incl. checked.json and path files), a
    handoff bundle, the viewer session snapshot, and a real static export
    extended with the reads."""
    import contextlib
    import io

    from karto.snapshot import session_snapshot

    forbidden = (
        FAKE_FIXTURE_SECRET,
        "MemoryError",
        "unbounded invoice cache",
        "settlement batch #4821",
        "replaying pending settlement queue",
        # Loki-only markers: lines that exist only in the Loki fixture.
        "settlement batch #4820",
        "loaded settlement queue",
    )

    def scan_bytes(raw: bytes, where: str) -> None:
        for marker in forbidden:
            assert marker.encode("utf-8") not in raw, f"{marker!r} leaked into {where}"

    runtime = build_runtime(_config_with_repo(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            # The incident investigation, plus the crash-log read.
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "payments-9a1b", "container": "payments", "previous": True},
            )
            await client.call_tool(
                "grafana_alerting_rules_read",
                {"operation": "get", "rule_uid": "checkout-high-5xx"},
            )
            await client.call_tool(
                "grafana_query_loki_logs",
                {"datasourceUid": "loki",
                 "logql": '{namespace="shop", pod="payments-9a1b"}'},
            )
            await client.call_tool(
                "grafana_query_loki_patterns",
                {"datasourceUid": "loki",
                 "logql": '{namespace="shop", pod="payments-9a1b"}'},
            )
            # The incident path first (freezes cleanly), then a second path
            # that CONTAINS the PodLog node.
            answer = (
                await client.call_tool(
                    "graph_path",
                    {"start": "Alert:CheckoutHigh5xx/shop/checkout-7f9c", "end_type": "PullRequest"},
                )
            ).structured_content
            assert answer["found"] is True
            scope = (await client.call_tool("fix_scope", {})).structured_content
            bundle = (
                await client.call_tool(
                    "handoff_bundle",
                    {"proposal": "Raise the payments memory limit; nothing was written."},
                )
            ).structured_content
            log_key = runtime.graph.node_keys("PodLog")[0]
            log_answer = (
                await client.call_tool(
                    "graph_path",
                    {"start": f"PodLog:{log_key}", "end_type": "ImageTag",
                     "question": "Why does payments keep restarting?"},
                )
            ).structured_content
            assert [n["type"] for n in log_answer["nodes"]] == ["PodLog", "Pod", "ImageTag"]
            loki_key = runtime.graph.node_keys("LokiLog")[0]
            loki_answer = (
                await client.call_tool(
                    "graph_path",
                    {"start": f"LokiLog:{loki_key}", "end_type": "ImageTag",
                     "question": "Why does payments keep restarting?"},
                )
            ).structured_content
            assert [n["type"] for n in loki_answer["nodes"]] == ["LokiLog", "Pod", "ImageTag"]
            assert loki_answer["edges"][0]["type"] == "LOGS_OF"
            # Log reads keep no recent_results sample: the raw logql (and
            # pods_log arguments) never reaches the draft_mapping replay.
            assert not any(
                s["tool"] in ("query_loki_logs", "query_loki_patterns", "pods_log")
                for s in runtime.recent_results
            )
            return scope, bundle, session_snapshot(runtime)

        scope, bundle, snapshot = _run(runtime, scenario)
    finally:
        runtime.close()

    # Viewer session snapshot (graph + last answer with its LokiLog path).
    assert any(n["labels"] == ["PodLog"] for n in snapshot["nodes"])
    assert any(n["labels"] == ["LokiLog"] for n in snapshot["nodes"])
    scan_bytes(json.dumps(snapshot).encode("utf-8"), "session snapshot")
    # The raw LogQL query text is never kept anywhere either.
    raw_logql = '{namespace="shop", pod="payments-9a1b"}'
    assert raw_logql not in json.dumps(snapshot)
    assert raw_logql not in json.dumps(list(runtime.recent_results))

    # Handoff bundle: brief, manifest, mcp.json and the copied path file.
    bundle_dir = Path(bundle["bundle_dir"])
    assert {p.name for p in bundle_dir.iterdir()} == {
        "brief.md", "manifest.json", "mcp.json", scope["path_file"],
    }

    # Every ledger file, including checked.json, both path files and the
    # bundle's verified copy of the frozen path file.
    ledger_dir = runtime.ledger.directory
    files = [p for p in ledger_dir.rglob("*") if p.is_file()]
    names = {p.name for p in files}
    assert {"answers.jsonl", "calls.jsonl", "checked.json"} <= names
    assert sum(
        p.name.startswith("path_") and p.suffix == ".rl" and "handoff" not in p.parts
        for p in files
    ) == 3
    assert any("handoff" in p.parts and p.suffix == ".rl" for p in files)
    for file in files:
        scan_bytes(file.read_bytes(), str(file))

    # A real static export, extended with pods_log reads AFTER the scripted
    # scenario (the demo's own count checks stay intact; the final snapshot
    # and export include the PodLog node and its metadata).
    class LogDemo(Demo):
        async def scenario(self):
            await super().scenario()
            async with Client(self.runtime.proxy) as client:
                await self.call(
                    client,
                    "kubernetes_pods_log",
                    {"namespace": "shop", "name": "payments-9a1b",
                     "container": "payments", "previous": True},
                )
                log_key = self.runtime.graph.node_keys("PodLog")[0]
                await self.path(
                    client, start=f"PodLog:{log_key}", end_type="ImageTag", question=Q3,
                )
                await self.call(
                    client,
                    "grafana_query_loki_logs",
                    {"datasourceUid": "loki",
                     "logql": '{namespace="shop", pod="payments-9a1b"}'},
                )
                loki_key = self.runtime.graph.node_keys("LokiLog")[0]
                await self.path(
                    client, start=f"LokiLog:{loki_key}", end_type="ImageTag", question=Q3,
                )
                await self.call(
                    client,
                    "grafana_query_loki_patterns",
                    {"datasourceUid": "loki",
                     "logql": '{namespace="shop", pod="payments-9a1b"}'},
                )

    site = tmp_path / "site"
    out = io.StringIO()
    import karto.demo as demo_module
    from karto.demo import Q3

    original_demo = demo_module.Demo
    demo_module.Demo = LogDemo
    try:
        with contextlib.redirect_stdout(out):
            # Recorded scenarios are committed inputs whose answer prose may
            # quote fixture logs (covered by the replay-frame export tests);
            # this scan targets outputs derived from THIS runtime's reads.
            code = cli_main(
                ["export-static", "--out", str(site), "--config", str(_config_with_repo(tmp_path)),
                 "--scenarios-dir", ""]
            )
    finally:
        demo_module.Demo = original_demo
    assert code == 0, out.getvalue()
    assert "DEMO OK" in out.getvalue() and "[FAIL]" not in out.getvalue()
    site_files = [p for p in site.rglob("*") if p.is_file()]
    assert any(p.name == "replay.js" for p in site_files)
    assert "PodLog" in (site / "graph.json").read_text(encoding="utf-8")
    assert "LokiLog" in (site / "graph.json").read_text(encoding="utf-8")
    for file in site_files:
        scan_bytes(file.read_bytes(), str(file))


def test_pod_log_does_not_invent_pod_when_unfetched_or_unnamespaced(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            # Call pods_log without fetching any Pod first, and once without namespace.
            await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "payments-9a1b", "previous": True},
            )
            await client.call_tool(
                "kubernetes_pods_log",
                {"name": "payments-9a1b", "previous": True},
            )

        _run(runtime, scenario)
        assert runtime.graph.node_keys("Pod") == []
        assert len(runtime.graph.node_keys("PodLog")) == 2
        edges = runtime.graph.db.execute(
            "MATCH ()-[r:LOGS_OF]->() RETURN count(r) AS n"
        ).fetchall()[0]["n"]
        assert edges == 0
    finally:
        runtime.close()


# -- tail capping, upstream overflow truncation, and secret scrubbing -------


def test_tail_capping_truncation_and_secret_patterns():
    seen_args: list[dict] = []
    registered = "my-custom-registered-secret-value-999"
    register_secret(registered)

    upstream = FastMCP("k8s-custom")

    @upstream.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def pods_log(
        name: str,
        namespace: str = "shop",
        container: str = "",
        tail: int = 100,
        previous: bool = False,
    ) -> CallToolResult:
        seen_args.append(
            {"name": name, "namespace": namespace, "container": container, "tail": tail, "previous": previous}
        )
        if name == "noisy":
            # Deliberately ignore `tail` and emit more lines than requested.
            lines = [f"2026-11-15T10:00:{i % 60:02d}Z INFO line-{i}" for i in range(POD_LOGS_MAX_TAIL + 50)]
            return CallToolResult(content=[TextContent(type="text", text="\n".join(lines) + "\n")])
        if name == "secrets":
            body = (
                f"2026-11-15T10:00:01Z INFO token={GH_TOKEN}\n"
                f"2026-11-15T10:00:02Z INFO aws={AWS_KEY}\n"
                f"2026-11-15T10:00:03Z INFO custom={registered}\n"
            )
            return CallToolResult(content=[TextContent(type="text", text=body)])
        if name == "err-secret":
            return CallToolResult(
                content=[TextContent(type="text", text=f"failed with {GH_TOKEN}")],
                isError=True,
            )
        if name == "structured":
            # A server that duplicates its logs into structuredContent (and
            # plants a token in a dict KEY and in meta): the text-only contract
            # must drop the whole second channel, not redact values only.
            body = "line1\nline2\nline3\n"
            return CallToolResult(
                content=[TextContent(type="text", text=body)],
                structuredContent={
                    "logs": body,
                    GH_TOKEN: {"token": GH_TOKEN, "aws": AWS_KEY},
                },
                meta={"trace": GH_TOKEN, GH_TOKEN: "x"},
            )
        if name == "err-structured":
            body = "\n".join(f"err-line-{i} token={GH_TOKEN}" for i in range(5)) + "\n"
            return CallToolResult(
                content=[TextContent(type="text", text=body)],
                structuredContent={"logs": body, GH_TOKEN: GH_TOKEN},
                meta={"trace": GH_TOKEN},
                isError=True,
            )
        return CallToolResult(content=[TextContent(type="text", text="plain line without timestamp\n")])

    recorded: list = []
    recorder = CallRecorder(
        ("kubernetes",),
        processor=recorded.append,
        retain_results=False,
    )
    proxy = FastMCP("test-proxy")
    from fastmcp.server import create_proxy
    from karto.tool_routing import RegisterTools

    mounted = create_proxy(upstream, mode="auto")
    mounted.add_transform(RegisterTools(recorder.router, "kubernetes", "kubernetes"))
    proxy.mount(mounted, namespace="kubernetes")
    proxy.add_middleware(recorder)
    recorder.server = proxy

    async def scenario():
        async with Client(proxy) as client:
            # 1. Requesting tail > max clamps upstream arg AND caps returned lines.
            big = await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "noisy", "tail": 5000},
            )
            # 2. Requesting tail <= 0 defaults to POD_LOGS_DEFAULT_TAIL.
            zero = await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "plain", "tail": 0},
            )
            negative = await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "plain", "tail": -5},
            )
            # 3. Non-integer / boolean tail is refused.
            bad_bool = None
            try:
                await client.call_tool(
                    "kubernetes_pods_log",
                    {"namespace": "shop", "name": "plain", "tail": True},
                )
            except ToolError as exc:
                bad_bool = str(exc)
            # 4. Registered secrets and credential patterns are scrubbed.
            sec = await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "secrets", "tail": 10},
            )
            # 5. Error responses are scrubbed too and never passed to processor.
            err = await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "err-secret", "tail": 10},
                raise_on_error=False,
            )
            # 6. Structured channels must not bypass the cap or the redactor,
            # on success or error results, whatever tail is requested.
            structured = await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "structured", "tail": 1},
            )
            err_structured = await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "err-structured", "tail": 2},
                raise_on_error=False,
            )
            return big, zero, negative, bad_bool, sec, err, structured, err_structured

    big, zero, negative, bad_bool, sec, err, structured, err_structured = asyncio.run(scenario())

    # Upstream received capped/defaulted tail values.
    assert seen_args[0]["tail"] == POD_LOGS_MAX_TAIL
    assert seen_args[1]["tail"] == POD_LOGS_DEFAULT_TAIL
    assert seen_args[2]["tail"] == POD_LOGS_DEFAULT_TAIL

    # Output was truncated to the last POD_LOGS_MAX_TAIL lines + 1 notice header.
    big_lines = big.content[0].text.splitlines()
    assert f"tail capped at {POD_LOGS_MAX_TAIL} lines" in big_lines[0]
    assert f"truncated to last {POD_LOGS_MAX_TAIL} lines" in big_lines[0]
    assert len(big_lines) == POD_LOGS_MAX_TAIL + 1
    assert big_lines[-1].endswith(f"line-{POD_LOGS_MAX_TAIL + 49}")
    assert f"line-0" not in big.content[0].text

    assert f"tail defaulted to {POD_LOGS_DEFAULT_TAIL} lines" in zero.content[0].text
    assert f"tail defaulted to {POD_LOGS_DEFAULT_TAIL} lines" in negative.content[0].text
    assert bad_bool is not None and "tail must be an integer" in bad_bool

    sec_text = sec.content[0].text
    for secret in (GH_TOKEN, AWS_KEY, registered):
        assert secret not in sec_text
    assert sec_text.count("[REDACTED]") == 3

    assert err.is_error is True
    assert GH_TOKEN not in err.content[0].text
    assert "[REDACTED]" in err.content[0].text

    # Structured/meta channels are dropped entirely: no unbounded duplicate
    # logs, no token in a dict key or value, on success AND error results.
    for res, last_line, gone_lines in (
        (structured, "line3", ("line1", "line2")),
        (err_structured, "err-line-4", ("err-line-0", "err-line-1", "err-line-2")),
    ):
        assert res.structured_content is None
        # FastMCP adds its own serverInfo meta client-side; only that survives.
        assert set(res.meta or {}) <= {"io.modelcontextprotocol/serverInfo"}
        text = res.content[0].text
        assert last_line in text
        assert all(line not in text for line in gone_lines)
        assert GH_TOKEN not in text and AWS_KEY not in text
        assert "truncated to last" in text
    assert err_structured.is_error is True
    assert "[REDACTED]" in err_structured.content[0].text

    # Processor saw every completed call (error accounting included), with
    # metadata only for successful reads and no text or result for errors.
    assert len(recorded) == 7
    assert recorded[0].text is None
    assert recorded[0].result["line_count"] == POD_LOGS_MAX_TAIL
    assert recorded[1].result["line_count"] == 1
    assert "first_timestamp" not in recorded[1].result
    assert "last_timestamp" not in recorded[1].result
    assert recorded[4].upstream_error is True
    assert recorded[4].result is None and recorded[4].text is None
    assert recorded[5].result["line_count"] == 1
    assert recorded[6].upstream_error is True
    assert recorded[6].result is None and recorded[6].text is None


# -- failed reads keep their evidence accounting -----------------------------


def test_failed_non_log_read_keeps_call_accounting_without_mapping(tmp_path):
    """A completed isError read (not pods_log) must still reach the evidence
    counters: checked.json.tool_calls matches timing.call_count, while no
    domain record or ToolCall node is mapped from the error result."""
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:

        async def scenario(client):
            return await client.call_tool(
                "kubernetes_resources_get",
                {"apiVersion": "v1", "kind": "ConfigMap", "namespace": "shop", "name": "missing"},
                raise_on_error=False,
            )

        result = _run(runtime, scenario)
    finally:
        runtime.close()

    assert result.is_error is True
    checked = json.loads((runtime.ledger.directory / "checked.json").read_text())
    assert checked["tool_calls"] == [
        {"server": "kubernetes", "tool": "resources_get", "count": 1}
    ]
    assert checked["timing"]["call_count"] == 1
    assert "ToolCall" not in checked["node_counts"]
    assert checked["empty_tool_calls"] == []
    assert list(runtime.recent_results) == []


# -- fix_scope restriction --------------------------------------------------


def test_fix_scope_allows_pods_log_only_for_on_path_pods(tmp_path, monkeypatch):
    calls_log = tmp_path / "calls.log"
    writes_log = tmp_path / "writes.log"
    monkeypatch.setenv("KARTO_STUB_CALL_LOG", str(calls_log))
    monkeypatch.setenv("KARTO_STUB_WRITE_LOG", str(writes_log))

    runtime = build_runtime(_config_with_repo(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool(
                "grafana_alerting_rules_read",
                {"operation": "get", "rule_uid": "checkout-high-5xx"},
            )
            await client.call_tool(
                "graph_path",
                {"start": "Alert:CheckoutHigh5xx/shop/checkout-7f9c", "end_type": "PullRequest"},
            )
            scope = (await client.call_tool("fix_scope", {})).structured_content

            # On-path Pod (shop/checkout-7f9c) is allowed with optional args.
            ok = await client.call_tool(
                "kubernetes_pods_log",
                {"namespace": "shop", "name": "checkout-7f9c", "container": "checkout", "tail": 25},
            )
            before_refusals = calls_log.read_text().splitlines()

            refusals = []
            for bad_args in (
                # Off-path Pod
                {"namespace": "shop", "name": "payments-9a1b", "previous": True},
                # Wrong namespace
                {"namespace": "staging", "name": "checkout-7f9c"},
                # Missing namespace
                {"name": "checkout-7f9c"},
                # Extra disallowed context/cluster override
                {"namespace": "shop", "name": "checkout-7f9c", "context": "other-cluster"},
            ):
                try:
                    await client.call_tool("kubernetes_pods_log", bad_args)
                    refusals.append(None)
                except ToolError as exc:
                    refusals.append(str(exc))

            after_refusals = calls_log.read_text().splitlines()
            return scope, ok, refusals, before_refusals, after_refusals

        scope, ok, refusals, before_refusals, after_refusals = _run(runtime, scenario)
    finally:
        runtime.close()

    allowed = {(e["server"], e["tool"]): e["args"] for e in scope["allowed_reads"]}
    assert allowed[("kubernetes", "pods_log")] == {
        "name": ["checkout-7f9c"],
        "namespace": ["shop"],
    }
    assert "TypeError in round_tax" in ok.content[0].text
    assert all(msg and "outside the active fix scope" in msg for msg in refusals)
    # None of the refused pods_log calls reached the upstream stub.
    assert after_refusals == before_refusals
    policy_records = [
        json.loads(line)
        for line in (runtime.ledger.directory / "policy.jsonl").read_text().splitlines()
    ]
    refused_logs = [
        r for r in policy_records if r.get("record") == "write_refused" and r.get("tool") == "pods_log"
    ]
    assert len(refused_logs) == 4
    assert all(r["reason_class"] == OUTSIDE_FIX_SCOPE for r in refused_logs)


def test_pods_log_through_live_session_runs_capping_once(tmp_path):
    from karto.config import load_settings
    from karto.connections import LiveSession

    settings = load_settings(_config_with_repo(tmp_path))
    live = LiveSession(settings, data_dir=tmp_path / "data")
    try:

        async def scenario():
            async with Client(live.front) as client:
                return await client.call_tool(
                    "kubernetes_pods_log",
                    {"namespace": "shop", "name": "payments-9a1b", "previous": True},
                )

        res = asyncio.run(scenario())
    finally:
        live.close()

    text = res.content[0].text
    assert text.count("[karto: tail defaulted to 200 lines (max 1000)]") == 1
    assert FAKE_FIXTURE_SECRET not in text
    assert "[REDACTED]" in text
    assert "MemoryError" in text

