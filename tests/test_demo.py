"""Section 4: ``karto demo`` and the Phase 3 snapshot hook."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from pathlib import Path

from fastmcp import Client

from karto.config import build_runtime
from karto.demo import run_demo
from karto.snapshot import session_snapshot

ROOT = Path(__file__).resolve().parents[1]


def _run_demo(tmp_path):
    # Capture at the Python level only: capsys would redirect the OS stdout the
    # stdio stub subprocesses inherit and break their MCP pipes.
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = run_demo(ROOT / "proxy.yaml", evidence_root=tmp_path)
    return code, buffer.getvalue()


def test_demo_exits_zero_and_writes_the_ledger(tmp_path):
    code, out = _run_demo(tmp_path)
    assert code == 0
    assert "DEMO OK" in out
    assert "[FAIL]" not in out
    # All three questions and every expected step are reported.
    assert "Question 1: Is pull request #42 live, and where?" in out
    assert "Question 2: Why is checkout failing?" in out
    assert "Question 3: Why does payments keep restarting?" in out
    assert "OOMKilled at 10:06, 7 restarts, BackOff event time 10:07" in out
    assert "nodes=25 edges=31" in out
    assert "nodes=22 edges=27" in out
    assert "it does not claim a cause" in out

    # The ledger directory is printed and holds the three found paths plus the
    # two partial ones (the first two answers, before the paths complete).
    sessions = list(tmp_path.iterdir())
    assert len(sessions) == 1
    directory = sessions[0]
    records = [
        json.loads(line)
        for line in (directory / "answers.jsonl").read_text().splitlines()
    ]
    assert len(records) == 5
    assert sum(record["found"] for record in records) == 3
    assert sum(record["partial"] for record in records) == 2
    assert len(list(directory.glob("path_*.rl"))) == 5
    assert (directory / "join_stats.jsonl").exists()
    for name in ("path_0001.rl", "path_0002.rl"):
        assert name in out


def test_demo_fails_nonzero_when_a_step_is_wrong(tmp_path, monkeypatch):
    # Force a count mismatch by capping nodes so the graph truncates early.
    import karto.demo as demo_module

    original = demo_module.build_runtime

    def capped(config, evidence_root=None):
        runtime = original(config, evidence_root=evidence_root)
        runtime.mapper.node_cap = 1
        return runtime

    monkeypatch.setattr(demo_module, "build_runtime", capped)
    code, out = _run_demo(tmp_path)
    assert code == 1
    assert "DEMO FAILED" in out


def test_session_snapshot_exports_graph_and_last_answer(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            await client.call_tool(
                "graph_path", {"start": "PullRequest:42", "end_type": "Pod"}
            )

    try:
        asyncio.run(scenario())
        snapshot = session_snapshot(runtime)
        assert snapshot["session_id"] == runtime.run_id
        assert snapshot["node_count"] == len(snapshot["nodes"])
        assert snapshot["edge_count"] == len(snapshot["edges"])
        assert snapshot["node_count"] >= 2
        assert snapshot["last_answer"] is not None
        assert snapshot["last_answer"]["found"] is False
        assert "join_stats" in snapshot
        # Provenance is present on nodes and edges.
        assert all("props" in node for node in snapshot["nodes"])
        assert all("props" in edge for edge in snapshot["edges"])
    finally:
        runtime.close()