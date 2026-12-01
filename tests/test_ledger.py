"""Section 2: the per-session evidence ledger."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import relate
from fastmcp import Client

from karto.config import build_runtime
from karto.ledger import SCHEMA_VERSION

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
ALERT = "CheckoutHigh5xx/shop/checkout-7f9c"

RELEASE = [
    (
        "github_pull_request_read",
        {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
    ),
    ("github_list_commits", {"owner": "demo", "repo": "shop"}),
    ("kubernetes_pods_list", {}),
    ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": "checkout-high-5xx"}),
]


def _session(tmp_path, questions=None):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    questions = questions or {}

    async def scenario():
        async with Client(runtime.proxy) as client:
            for name, args in RELEASE:
                await client.call_tool(name, args)
            await client.call_tool(
                "graph_path",
                {
                    "start": "PullRequest:42",
                    "end_type": "Pod",
                    "question": questions.get("q1", "Is PR 42 live?"),
                },
            )
            await client.call_tool(
                "graph_path",
                {
                    "start": f"Alert:{ALERT}",
                    "end_type": "PullRequest",
                    "question": questions.get("q2", "Why is checkout failing?"),
                },
            )

    try:
        asyncio.run(scenario())
        return runtime
    finally:
        runtime.close()


def _records(directory):
    return [
        json.loads(line)
        for line in (directory / "answers.jsonl").read_text().splitlines()
    ]


def test_answer_records_carry_every_field_and_matching_digest(tmp_path):
    runtime = _session(tmp_path)
    directory = runtime.ledger.directory
    records = _records(directory)
    assert len(records) == 2
    assert all(record["found"] for record in records)

    required = {
        "schema_version",
        "record",
        "session_id",
        "question",
        "start",
        "end",
        "found",
        "truncated",
        "time_order",
        "path_subgraph_file",
        "path_subgraph_sha256",
        "hints",
        "nodes",
        "hops",
        "summary",
    }
    for index, record in enumerate(records, start=1):
        assert required <= set(record)
        assert record["schema_version"] == SCHEMA_VERSION
        assert record["record"] == "answer_path"
        assert record["session_id"] == runtime.run_id
        assert record["path_subgraph_file"] == f"path_{index:04d}.rl"
        # The digest is computed after the file is closed and matches it.
        path_file = directory / record["path_subgraph_file"]
        digest = hashlib.sha256(path_file.read_bytes()).hexdigest()
        assert record["path_subgraph_sha256"] == digest
        # Every hop cites its calls, rule, basis and match; join hops carry join_key.
        for hop in record["hops"]:
            assert hop["calls"]
            assert {
                "edge_type",
                "from",
                "to",
                "join_key",
                "join_value",
                "basis",
                "rules",
                "match",
                "calls",
            } <= set(hop)
            assert hop["basis"] in ("record", "join")
            assert hop["rules"]
            assert hop["match"]


def test_partial_answers_record_the_chain_and_export_a_path_file(tmp_path):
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
    finally:
        runtime.close()

    record = _records(runtime.ledger.directory)[0]
    directory = runtime.ledger.directory
    assert record["found"] is False
    assert record["partial"] is True
    # The reachable chain is recorded and exported like a found path.
    assert record["nodes"] == [{"type": "PullRequest", "key": "demo/shop#42"}]
    assert record["path_subgraph_file"] == "path_0001.rl"
    path_file = directory / record["path_subgraph_file"]
    assert record["path_subgraph_sha256"] == hashlib.sha256(
        path_file.read_bytes()
    ).hexdigest()
    # The first missing record is named at the chain's end.
    assert record["missing"]["type"] == "Commit"
    assert "not fetched" in record["missing"]["hint"]
    assert record["missing"]["produced_by"] == "github"
    assert record["summary"].startswith("partial:")
    # The dangling-join hints are still recorded alongside.
    assert record["hints"]
    assert any("no Commit linked" in hint["hint"] for hint in record["hints"])
    # The exported partial path verifies like a found one (verify-evidence and
    # the Incidents tab both check its digest).
    from karto.handoff import verify_evidence
    from karto.incidents import read_incident

    assert verify_evidence(directory / "answers.jsonl") == 0
    (directory / "calls.jsonl").unlink()
    checked_path = directory / "checked.json"
    checked = json.loads(checked_path.read_text())
    checked.pop("timing", None)
    checked_path.write_text(json.dumps(checked))
    assert verify_evidence(directory / "answers.jsonl") == 0
    detail = read_incident(tmp_path, runtime.run_id)
    assert detail["timing"] is None
    assert detail["path_count"] == 1 and detail["partial_count"] == 1
    assert detail["answers"][0]["verification"] == "verified"
    assert detail["answers"][0]["snapshot"]["last_answer"]["partial"] is True


def test_a_missing_start_records_hints_without_a_path_file(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool(
                "graph_path", {"start": "PullRequest:9999", "end_type": "Pod"}
            )

    try:
        asyncio.run(scenario())
    finally:
        runtime.close()

    record = _records(runtime.ledger.directory)[0]
    assert record["found"] is False
    assert record["partial"] is False
    assert record["path_subgraph_file"] is None
    assert record["path_subgraph_sha256"] is None
    assert record["hints"]
    assert not list(runtime.ledger.directory.glob("path_*.rl"))


def test_path_subgraph_reopens_with_only_path_nodes_and_provenance(tmp_path):
    runtime = _session(tmp_path)
    directory = runtime.ledger.directory
    # The incident path: Alert -> Pod -> ImageTag -> Commit -> PullRequest.
    path_file = directory / "path_0002.rl"
    db = relate.connect(str(path_file), read_only=True)
    try:
        labels = {
            row["label"]: row["n"]
            for row in db.execute(
                "MATCH (n) RETURN labels(n)[0] AS label, count(n) AS n"
            ).fetchall()
        }
        # Five path nodes, their ToolCalls, and exactly one LedgerMeta.
        assert labels["Alert"] == 1
        assert labels["Pod"] == 1
        assert labels["ImageTag"] == 1
        assert labels["Commit"] == 1
        assert labels["PullRequest"] == 1
        assert labels["LedgerMeta"] == 1
        assert labels["ToolCall"] >= 1
        # No unrelated nodes leaked into the path file.
        assert set(labels) <= {
            "Alert",
            "Pod",
            "ImageTag",
            "Commit",
            "PullRequest",
            "ToolCall",
            "LedgerMeta",
        }
        meta = db.execute(
            "MATCH (m:LedgerMeta) RETURN m.schema_version AS v"
        ).fetchall()[0]["v"]
        assert meta == SCHEMA_VERSION
        edge_rows = db.execute(
            "MATCH ()-[r]->() RETURN type(r) AS type, properties(r) AS props"
        ).fetchall()
        edge_types = {row["type"] for row in edge_rows}
        assert {"FIRED_ON", "RUNS_IMAGE", "BUILT_FROM", "MERGED_VIA", "OBSERVED"} <= edge_types
        by_type = {row["type"]: dict(row["props"]) for row in edge_rows if row["type"] != "OBSERVED"}
        assert by_type["RUNS_IMAGE"]["basis"] == "record"
        assert by_type["RUNS_IMAGE"]["match"] == "same-record"
        assert by_type["RUNS_IMAGE"]["rules"] == [
            "kubernetes/pods_list:Pod-[RUNS_IMAGE]->(ImageTag)"
        ]
        assert by_type["BUILT_FROM"]["basis"] == "join"
        assert by_type["BUILT_FROM"]["match"] == "normalised:strip_v_prefix+lowercase"
        assert by_type["BUILT_FROM"]["rules"] == ["ImageTag.tag -> Commit.sha"]
    finally:
        db.close()


def test_question_is_redacted_before_it_reaches_the_ledger(tmp_path):
    runtime = _session(
        tmp_path, questions={"q1": f"Is PR 42 live? token={TOKEN}"}
    )
    record = _records(runtime.ledger.directory)[0]
    assert TOKEN not in record["question"]
    assert "[REDACTED]" in record["question"]


def test_checked_counts_on_close_include_calls_beyond_recorder_history(tmp_path):
    from datetime import UTC, datetime
    from karto.proxy import ToolCallRecord

    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    for i in range(105):
        runtime._process(ToolCallRecord(
            str(i), runtime.run_id, "github", "unmapped_read", "github_unmapped_read",
            {"secret": TOKEN}, {"key": "must-not-persist"}, datetime.now(UTC),
        ))
    runtime.graph.upsert_node("Pod", "private-key", {"secret": TOKEN})
    runtime.close()
    checked = json.loads((runtime.ledger.directory / "checked.json").read_text())
    assert checked["schema_version"] == SCHEMA_VERSION
    assert checked["record"] == "checked"
    assert checked["session_id"] == runtime.run_id
    assert checked["node_counts"] == {"Pod": 1}
    assert checked["tool_calls"] == [{"server": "github", "tool": "unmapped_read", "count": 105}]
    assert checked["started_at"] <= checked["ended_at"]
    assert not any(value in json.dumps(checked) for value in (TOKEN, "private-key", "must-not-persist"))


def test_checked_records_empty_mapped_results_not_unmapped_filtered_or_capped(tmp_path):
    from datetime import UTC, datetime
    from karto.proxy import ToolCallRecord

    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    runtime.mapper.node_cap = 1
    calls = [
        ("pods_list", []),
        ("pods_list", []),
        ("pods_list", [{"metadata": {"name": "api", "namespace": "shop"}}]),
        ("pods_list", [{"kind": "Secret", "data": {"value": "secret"}}]),
        ("pods_list", "malformed"),
        ("unmapped_read", []),
    ]
    try:
        for i, (tool, payload) in enumerate(calls):
            runtime._process(ToolCallRecord(
                str(i), runtime.run_id, "kubernetes", tool, f"kubernetes_{tool}",
                {}, payload, datetime.now(UTC),
            ))
    finally:
        runtime.close()
    checked = json.loads((runtime.ledger.directory / "checked.json").read_text())
    assert checked["empty_tool_calls"] == [
        {"server": "kubernetes", "tool": "pods_list", "count": 2},
    ]
    assert checked["tool_calls"] == [
        {"server": "kubernetes", "tool": "pods_list", "count": 5},
        {"server": "kubernetes", "tool": "unmapped_read", "count": 1},
    ]


def test_join_stats_written_on_close_with_mapping_revisions(tmp_path):
    runtime = _session(tmp_path)
    stats_file = runtime.ledger.directory / "join_stats.jsonl"
    stats = [json.loads(line) for line in stats_file.read_text().splitlines()]
    by_rule = {record["rule"]: record for record in stats}
    assert len(stats) == len(by_rule) == len(runtime.mapper.join_stats())
    assert set(by_rule) == set(runtime.mapper.join_stats())
    for record in stats:
        assert record["record"] == "join_stats"
        assert record["session_id"] == runtime.run_id
        assert record["mapping_rev"]
        assert {"matched", "dangling"} <= set(record)
    assert by_rule["Commit.repo+pr_number -> PullRequest.repo+number"]["matched"] == 1


def test_ledger_holds_no_raw_results_or_secrets(tmp_path):
    runtime = _session(tmp_path)
    directory = runtime.ledger.directory
    # Only the proxy's own files exist; no raw tool-result or history dumps.
    names = {path.name for path in directory.iterdir()}
    assert names <= {"answers.jsonl", "calls.jsonl", "routes.jsonl", "join_stats.jsonl", "checked.json", "path_0001.rl", "path_0002.rl"}
    for path in directory.iterdir():
        if path.suffix == ".rl":
            continue
        assert TOKEN not in path.read_text()
    # The redacted graph properties in the path files carry no secret either.
    for path in directory.glob("path_*.rl"):
        db = relate.connect(str(path), read_only=True)
        try:
            props = json.dumps(
                [
                    row["props"]
                    for row in db.execute(
                        "MATCH (n) RETURN properties(n) AS props"
                    ).fetchall()
                ]
            )
            assert TOKEN not in props
        finally:
            db.close()


def test_valid_mapped_identity_survives_but_unresolved_credential_is_redacted(tmp_path):
    # Item 5 boundary: a valid alert key resolved against the mapped graph stays
    # intact in the returned answer, the persisted record and the viewer
    # snapshot; an unresolved credential-shaped reference is still redacted.
    from karto.snapshot import session_snapshot

    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            for name, args in RELEASE:
                await client.call_tool(name, args)
            found = await client.call_tool(
                "graph_path",
                {"start": f"Alert:{ALERT}", "end_type": "PullRequest", "question": "why?"},
            )
            incident_snapshot = session_snapshot(runtime)
            unresolved = await client.call_tool(
                "graph_path",
                {"start": f"Pod:{TOKEN}", "end_type": "PullRequest"},
            )
            return found.structured_content, unresolved.structured_content, incident_snapshot

    try:
        found, unresolved, snapshot = asyncio.run(scenario())
    finally:
        runtime.close()

    # Returned answer: the trusted alert identity is intact.
    assert found["found"]
    assert found["nodes"][0]["key"] == ALERT
    assert ALERT in found["summary"]

    records = _records(runtime.ledger.directory)
    incident, credential = records[0], records[1]
    # Persisted record: alert key intact in start ref and summary.
    assert incident["start"] == {"type": "Alert", "key": ALERT}
    assert ALERT in incident["summary"]
    assert incident["nodes"][0]["key"] == ALERT
    # Viewer snapshot exposes the same intact identity.
    last = snapshot["last_answer"]
    assert last["start"]["key"] == ALERT
    assert ALERT in last["summary"]

    # The unresolved credential-shaped reference is redacted everywhere it is
    # persisted, and never leaks into answers.jsonl.
    assert credential["found"] is False
    assert credential["start"]["key"] == "[REDACTED]"
    assert TOKEN not in credential["summary"]
    assert "[REDACTED]" in credential["summary"]
    assert TOKEN not in (runtime.ledger.directory / "answers.jsonl").read_text()