"""Review regressions.

One test per review blocker, each reproducing the failing case the reviewer
demonstrated and asserting the fixed behaviour over the real runtime path.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import json
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from karto import cli
from karto.config import build_runtime, load_settings, mcp_config
from karto.mapper import load_mappings
from karto.snapshot import session_snapshot

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
PR_ARGS = {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_port(
    port: int, proc: subprocess.Popen | None = None, timeout: float = 60.0
) -> None:
    """Poll until the port listens. Fail at once if the child exits, and show
    its captured stderr either way (a slow start under load gets 60 s)."""

    def stderr_tail() -> str:
        log = getattr(proc, "stderr_log", None)
        if log is None or not log.exists():
            return ""
        return "\n--- child stderr ---\n" + log.read_text(errors="replace")[-4000:]

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(
                f"serve on port {port} exited with {proc.returncode} before "
                f"listening{stderr_tail()}"
            )
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(
        f"serve on port {port} never became ready in {timeout:.0f}s{stderr_tail()}"
    )


def _serve_config(tmp_path: Path) -> Path:
    cfg = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    cfg["mappings"] = str(ROOT / "mappings")
    cfg["evidence_root"] = str(tmp_path / "evidence")
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return config


def _serve_http(config: Path, port: int) -> subprocess.Popen:
    import os

    env = {
        **os.environ,
        "FASTMCP_LOG_LEVEL": "CRITICAL",
        "FASTMCP_SHOW_SERVER_BANNER": "false",
        "FASTMCP_ENABLE_RICH_LOGGING": "false",
    }
    log = config.parent / f"serve-{port}.stderr"
    stderr = log.open("wb")
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "karto.cli",
            "serve",
            "--config",
            str(config),
            "--http",
            "--port",
            str(port),
            "--data-dir",
            str(config.parent / "data"),
            # Never the default 8765: a user's own demo may hold it.
            "--viewer-port",
            str(_free_port()),
        ],
        stdout=subprocess.DEVNULL,
        stderr=stderr,
        env=env,
    )
    stderr.close()  # the child holds its own descriptor
    proc.stderr_log = log  # read by _wait_for_port on timeout or exit
    return proc


# -- Blocker 1: invalid header values must never reach the transport/logs ----


def _header_settings(tmp_path: Path, value: str, name: str = "Authorization"):
    config = tmp_path / "proxy.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "mappings": str(ROOT / "mappings"),
                "evidence_root": str(tmp_path / "evidence"),
                "upstreams": {
                    "github": {
                        "prefix": "github",
                        "url": "http://127.0.0.1:9/mcp",
                        "headers": {name: "${KARTO_HEADER_PROBE}"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return load_settings(config)


# The original newline case plus the re-review's edge-whitespace variants: h11
# rejects each of these and echoes the complete credential in its error.
INVALID_HEADER_VALUES = [
    "Bearer TEST_SECRET_HEADER_VALUE\n",
    "Bearer TEST_SECRET_HEADER_VALUE ",
    " Bearer TEST_SECRET_HEADER_VALUE",
    "Bearer TEST_SECRET_HEADER_VALUE\t",
    "\tBearer TEST_SECRET_HEADER_VALUE",
]


@pytest.mark.parametrize("planted", INVALID_HEADER_VALUES)
def test_invalid_header_value_rejected_before_transport_and_never_logged(
    tmp_path, monkeypatch, planted
):
    # The reviewer planted a credential-bearing value with a trailing newline
    # (then a trailing space); httpx/h11 used to echo it in an "Illegal header
    # value" error that was logged.
    monkeypatch.setenv("KARTO_HEADER_PROBE", planted)
    settings = _header_settings(tmp_path, planted)

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        with pytest.raises(ValueError) as excinfo:
            mcp_config(settings)

    message = str(excinfo.value)
    # The error names only the upstream and header, never the value.
    assert "github" in message and "Authorization" in message
    assert "TEST_SECRET_HEADER_VALUE" not in message
    assert "invalid HTTP header value" in message
    # The planted value never reached stderr (it was rejected pre-transport).
    assert "TEST_SECRET_HEADER_VALUE" not in stderr.getvalue()


@pytest.mark.parametrize("planted", INVALID_HEADER_VALUES[1:])
def test_edge_whitespace_header_never_reaches_the_http_transport(tmp_path, planted):
    # The re-review probe: a real HTTP upstream is running and the planted
    # value differs only by edge whitespace. The runtime must reject it before
    # any transport is built, and the process's real stderr must not contain
    # the credential (a subprocess captures logging and tracebacks alike).
    port = _free_port()
    upstream = subprocess.Popen(
        [sys.executable, str(ROOT / "tests" / "http_upstream.py"), str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for_port(port, upstream)
        config = tmp_path / "proxy.yaml"
        config.write_text(
            yaml.safe_dump(
                {
                    "mappings": str(ROOT / "mappings"),
                    "evidence_root": str(tmp_path / "evidence"),
                    "upstreams": {
                        "github": {
                            "prefix": "github",
                            "url": f"http://127.0.0.1:{port}/mcp",
                            # From the environment: a literal credential in
                            # proxy.yaml is refused even earlier.
                            "headers": {"Authorization": "${KARTO_HEADER_PROBE}"},
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        probe = tmp_path / "header_probe.py"
        probe.write_text(
            "import asyncio\n"
            "from fastmcp import Client\n"
            "from karto.config import load_settings, ProxyRuntime\n"
            f"runtime = ProxyRuntime(load_settings({str(config)!r}))\n"
            "async def run():\n"
            "    async with Client(runtime.proxy) as client:\n"
            "        await client.list_tools()\n"
            "try:\n"
            "    asyncio.run(run())\n"
            "finally:\n"
            "    runtime.close()\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, str(probe)],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=ROOT,
            env={**os.environ, "KARTO_HEADER_PROBE": planted},
        )
        assert result.returncode != 0, "the invalid header must fail startup"
        assert "TEST_SECRET_HEADER_VALUE" not in result.stderr
        assert "TEST_SECRET_HEADER_VALUE" not in result.stdout
        assert "github" in result.stderr and "Authorization" in result.stderr
        assert "invalid HTTP header value" in result.stderr
    finally:
        upstream.terminate()
        try:
            upstream.wait(timeout=5)
        except subprocess.TimeoutExpired:
            upstream.kill()


def test_invalid_header_name_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("KARTO_HEADER_PROBE", "Bearer ok")
    settings = _header_settings(tmp_path, "Bearer ok", name="Bad Header")
    with pytest.raises(ValueError, match="not a valid HTTP header name"):
        mcp_config(settings)


def test_valid_header_value_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("KARTO_HEADER_PROBE", "Bearer valid-token")
    settings = _header_settings(tmp_path, "Bearer valid-token")
    resolved = mcp_config(settings)["mcpServers"]["github"]["headers"]
    assert resolved == {"Authorization": "Bearer valid-token"}


# -- Blocker 2: agent-supplied reference keys are redacted in the ledger -----


def test_agent_supplied_secret_reference_is_redacted_in_ledger_only(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            return await client.call_tool(
                "graph_path",
                {
                    "start": f"PullRequest:{TOKEN}",
                    "end_type": "Pod",
                    "question": f"where is {TOKEN}?",
                },
            )

    try:
        asyncio.run(scenario())
        text = (runtime.ledger.directory / "answers.jsonl").read_text()
        # The planted credential never reaches the persisted ledger...
        assert TOKEN not in text
        record = json.loads(text.splitlines()[0])
        assert "[REDACTED]" in record["start"]["key"]
        assert TOKEN not in record["question"]
        assert TOKEN not in (record["summary"] or "")
        # ...but the graph identity is untouched: no node was created or renamed
        # by the lookup, and the real key was used for the (unsuccessful) search.
        assert runtime.graph.node_keys("PullRequest") == []
        assert runtime.mapper.node_count == 0
    finally:
        runtime.close()


# -- Blocker 3: two HTTP clients share the graph; help documents it ----------


def test_two_http_clients_share_the_session_graph(tmp_path):
    config = _serve_config(tmp_path)
    port = _free_port()
    proc = _serve_http(config, port)
    try:
        _wait_for_port(port, proc)
        url = f"http://127.0.0.1:{port}/mcp"

        async def scenario():
            async with Client(url) as client_a:
                await client_a.call_tool("github_pull_request_read", PR_ARGS)
            # A fresh, independent client B immediately sees A's PR #42 record.
            async with Client(url) as client_b:
                result = await client_b.call_tool(
                    "graph_path", {"start": "PullRequest:42", "end_type": "Pod"}
                )
                return result.structured_content

        answer = asyncio.run(scenario())
        # If B had an isolated graph, PR #42 would not exist and there would be
        # no dangling-Commit hint. The hint proves B reads A's session graph.
        assert not answer["found"]
        assert any("no Commit linked" in h["hint"] for h in answer["hints"])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_serve_help_documents_http_sharing_and_exclusivity(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["serve", "--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "One proxy process serves one agent session." in out
    # The documented choice: sharing is explicit, not silent, and independent
    # sessions are not described as isolation. argparse wraps the description,
    # so collapse whitespace before matching phrases.
    flat = " ".join(out.split())
    assert "shares the same process-level graph" in flat
    assert "separate proxy processes and ports" in flat
    assert "not isolation" in flat
    # The spec's deployment rule, not a refusal promise: no second-client
    # refusal is claimed, and the reason is the missing stable session ID of
    # modern MCP clients (not a blanket claim about every HTTP mode).
    assert "does not refuse a second client" in flat
    assert "no stable session ID" in flat
    assert "deployment rule" in flat
    assert "is refused" not in flat


# -- Blocker 4: a single upstream maps unprefixed calls ----------------------


def test_single_upstream_maps_unprefixed_calls_and_bypasses_local_tools(tmp_path):
    config = tmp_path / "proxy.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "mappings": str(ROOT / "mappings"),
                "evidence_root": str(tmp_path / "evidence"),
                "upstreams": {
                    "github": {
                        "prefix": "github",
                        "command": [
                            sys.executable,
                            "-m",
                            "karto.stubs.fixtures",
                            "github",
                        ],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    runtime = build_runtime(config, evidence_root=tmp_path / "evidence")

    async def scenario():
        async with Client(runtime.proxy) as client:
            tools = {tool.name for tool in await client.list_tools()}
            # One upstream: FastMCP exposes tools without the server prefix.
            assert "get_commit" in tools and "github_get_commit" not in tools
            await client.call_tool(
                "get_commit", {"owner": "demo", "repo": "shop", "sha": SHA}
            )
            return await client.call_tool(
                "graph_path", {"start": f"Commit:{SHA}", "end_type": "PullRequest"}
            )

    try:
        answer = asyncio.run(scenario())
        # The unprefixed call was attributed to the sole server and mapped.
        assert "demo/shop@" + SHA in runtime.graph.node_keys("Commit")
        recorded = [
            (call.server, call.tool) for call in runtime.recorder.calls
        ]
        assert ("github", "get_commit") in recorded
        # The local graph tool is never recorded as an upstream call.
        assert all(tool != "graph_path" for _, tool in recorded)
        assert answer.structured_content is not None
    finally:
        runtime.close()


# -- Blocker 6: HTTP SIGTERM writes join stats from the lifespan -------------


def test_http_sigterm_writes_join_stats(tmp_path):
    config = _serve_config(tmp_path)
    port = _free_port()
    proc = _serve_http(config, port)
    try:
        _wait_for_port(port, proc)
        url = f"http://127.0.0.1:{port}/mcp"

        async def scenario():
            async with Client(url) as client:
                await client.call_tool(
                    "github_list_commits", {"owner": "demo", "repo": "shop"}
                )

        asyncio.run(scenario())
        # The ordinary docker/compose stop path: SIGTERM, not a force kill.
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    stats = list((tmp_path / "evidence").glob("*/join_stats.jsonl"))
    assert stats, "SIGTERM teardown must write join_stats.jsonl"
    records = [json.loads(line) for line in stats[0].read_text().splitlines()]
    rules = sum(
        len(mapping.joins)
        for mapping in load_mappings(ROOT / "mappings").servers.values()
    )
    assert len(records) == rules
    assert all(record["record"] == "join_stats" for record in records)


# -- Blocker 7: stubs reject inputs the real upstreams reject ----------------


def test_stubs_reject_missing_and_unsupported_arguments(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            async def raises(name, args):
                try:
                    await client.call_tool(name, args)
                except ToolError:
                    return True
                return False

            results = {}
            # GitHub v2.1.0 requires non-empty owner/repo (and sha for commits).
            results["list_commits_missing"] = await raises("github_list_commits", {})
            results["list_commits_empty_owner"] = await raises(
                "github_list_commits", {"owner": "", "repo": "shop"}
            )
            results["get_commit_missing_sha"] = await raises(
                "github_get_commit", {"owner": "demo", "repo": "shop"}
            )
            results["pr_read_unsupported_method"] = await raises(
                # get_diff is served (stage 2 needs it); get_status is not.
                "github_pull_request_read",
                {"method": "get_status", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            # Grafana v2.3.0 requires operation; get requires rule_uid; list is
            # served (test_grafana_list.py), versions is not a fixture selector.
            results["grafana_missing_operation"] = await raises(
                "grafana_alerting_rules_read", {"rule_uid": "checkout-high-5xx"}
            )
            results["grafana_unsupported_versions"] = await raises(
                "grafana_alerting_rules_read",
                {"operation": "versions", "rule_uid": "checkout-high-5xx"},
            )
            results["grafana_get_missing_uid"] = await raises(
                "grafana_alerting_rules_read", {"operation": "get"}
            )
            # A valid call still succeeds (control).
            ok = await client.call_tool(
                "github_list_commits", {"owner": "demo", "repo": "shop"}
            )
            results["valid_call_ok"] = bool(ok.content)
            return results

    try:
        results = asyncio.run(scenario())
        for key, value in results.items():
            assert value, f"expected rejection/success for {key}"
    finally:
        runtime.close()


def test_stubs_return_not_found_for_unsupported_selectors(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            pod = await client.call_tool(
                "kubernetes_pods_get", {"name": "does-not-exist", "namespace": "shop"}
            )
            rule = await client.call_tool(
                "grafana_alerting_rules_read",
                {"operation": "get", "rule_uid": "no-such-rule"},
            )
            return pod.content[0].text, rule.content[0].text

    try:
        pod_text, rule_text = asyncio.run(scenario())
        assert "not found" in pod_text
        assert "not found" in rule_text
    finally:
        runtime.close()


def test_github_stubs_check_repo_branch_and_detail_selectors(tmp_path):
    # Re-review follow-up: wrong owner/repo/branch selectors used to return
    # demo/shop records, and get_commit detail=none still carried stats/files.
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            results = {}
            results["wrong_repo_commits"] = await client.call_tool(
                "github_list_commits",
                {"owner": "not-demo", "repo": "not-shop", "sha": "missing-branch"},
            )
            results["wrong_branch_commits"] = await client.call_tool(
                "github_list_commits",
                {"owner": "demo", "repo": "shop", "sha": "missing-branch"},
            )
            results["wrong_repo_pr"] = await client.call_tool(
                "github_pull_request_read",
                {
                    "method": "get",
                    "owner": "not-demo",
                    "repo": "not-shop",
                    "pullNumber": 42,
                },
            )
            results["wrong_repo_commit"] = await client.call_tool(
                "github_get_commit",
                {"owner": "not-demo", "repo": "not-shop", "sha": SHA},
            )
            results["detail_none"] = await client.call_tool(
                "github_get_commit",
                {"owner": "demo", "repo": "shop", "sha": SHA, "detail": "none"},
            )
            results["detail_stats"] = await client.call_tool(
                "github_get_commit",
                {"owner": "demo", "repo": "shop", "sha": SHA, "detail": "stats"},
            )
            try:
                await client.call_tool(
                    "github_get_commit",
                    {
                        "owner": "demo",
                        "repo": "shop",
                        "sha": SHA,
                        "detail": "unsupported",
                    },
                )
                results["unsupported_detail_rejected"] = False
            except ToolError:
                results["unsupported_detail_rejected"] = True
            return results

    try:
        results = asyncio.run(scenario())
        # Unsupported selectors return the not-found shape, never demo data.
        for key in (
            "wrong_repo_commits",
            "wrong_branch_commits",
            "wrong_repo_pr",
            "wrong_repo_commit",
        ):
            text = results[key].content[0].text
            assert "not found" in text, key
            assert SHA not in text, key
            assert "demo/shop" not in text, key
        # detail=none omits stats and files in both text and structuredContent.
        none = results["detail_none"]
        none_text = json.loads(none.content[0].text)
        assert "stats" not in none_text and "files" not in none_text
        assert none_text["sha"] == SHA
        assert "stats" not in none.structured_content
        assert "files" not in none.structured_content
        assert none.structured_content["sha"] == SHA
        # detail=stats keeps them (control).
        stats = results["detail_stats"]
        assert "stats" in stats.structured_content
        assert "files" in stats.structured_content
        assert results["unsupported_detail_rejected"]
    finally:
        runtime.close()


# -- Blocker 8: snapshot edges keep endpoint identity ------------------------


def test_snapshot_edges_carry_endpoint_identity_for_two_pods(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        graph = runtime.graph
        graph.upsert_node("Pod", "pod-a")
        graph.upsert_node("Pod", "pod-b")
        graph.upsert_node("ImageTag", "img-a")
        graph.upsert_node("ImageTag", "img-b")
        graph.upsert_edge("Pod", "pod-a", "ImageTag", "img-a", "RUNS_IMAGE", "c1")
        graph.upsert_edge("Pod", "pod-b", "ImageTag", "img-b", "RUNS_IMAGE", "c2")
        snapshot = session_snapshot(runtime)
        runs = [e for e in snapshot["edges"] if e["type"] == "RUNS_IMAGE"]
        pairs = {(e["from"]["key"], e["to"]["key"]) for e in runs}
        # Two Pods with different ImageTags stay distinct, not collapsed.
        assert pairs == {("pod-a", "img-a"), ("pod-b", "img-b")}
        for edge in runs:
            assert edge["from"]["type"] == "Pod"
            assert edge["to"]["type"] == "ImageTag"
            assert set(edge["from"]) == {"type", "key"}
            assert set(edge["to"]) == {"type", "key"}
    finally:
        runtime.close()


# -- Item 10: the ledger keeps only the last answer in memory ----------------


def test_ledger_keeps_only_the_last_answer_in_memory(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool("github_pull_request_read", PR_ARGS)
            for index in range(3):
                await client.call_tool(
                    "graph_path",
                    {
                        "start": "PullRequest:42",
                        "end_type": "Pod",
                        "question": f"question {index}",
                    },
                )

    try:
        asyncio.run(scenario())
        # The on-disk history is complete...
        records = [
            json.loads(line)
            for line in (runtime.ledger.directory / "answers.jsonl")
            .read_text()
            .splitlines()
        ]
        assert len(records) == 3
        # ...but memory retains only the most recent answer, not a growing list.
        last = runtime.ledger.last_answer
        assert last is not None
        assert last["question"] == "question 2"
        assert not hasattr(runtime.ledger, "_answers")
    finally:
        runtime.close()