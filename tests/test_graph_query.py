"""The local, read-only ``graph_query`` tool and its EXPLAIN guard."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
from fastmcp import Client

from karto.config import build_runtime
from karto.graph import SessionGraph
from karto.graph_query import (
    NOTE,
    GraphQueryError,
    GraphQueryTool,
    bare_cypher,
    refuse_non_reads,
    scrub_rows,
)
from karto.graph_tools import QueryTimeout
from karto.mapper import Mapper

ROOT = Path(__file__).resolve().parents[1]


def _tool(graph, **kwargs):
    mapper = Mapper.from_directory(graph, ROOT / "mappings")
    return GraphQueryTool(graph, mapper, **kwargs)


def test_write_clauses_are_refused_before_the_plan():
    graph = SessionGraph()
    tool = _tool(graph)
    for query in (
        "CREATE (n:Rogue {key: 'x'})",
        "MERGE (n:Rogue {key: 'x'})",
        "MATCH (n) SET n.x = 1",
        "MATCH (n) DELETE n",
        "MATCH (n) DETACH DELETE n",
        "MATCH (n) REMOVE n.x",
    ):
        with pytest.raises(GraphQueryError, match="write clauses"):
            tool(query=query)


def test_load_csv_and_multi_statement_input_are_refused():
    graph = SessionGraph()
    tool = _tool(graph)
    with pytest.raises(GraphQueryError, match="write clauses"):
        tool(query="LOAD CSV FROM 'http://example.invalid/x.csv' AS row RETURN row")
    with pytest.raises(GraphQueryError, match="multi-statement"):
        tool(query="MATCH (n) RETURN n; MATCH (m) RETURN m")
    # A trailing semicolon is one statement, and a semicolon inside a string
    # literal or comment is content, never a statement separator.
    assert tool(query="MATCH (n) RETURN count(n) AS c;")["rows"] == [{"c": 0}]
    assert tool(query="MATCH (n) WHERE n.note = 'a;b' RETURN count(n) AS c")["rows"] == [{"c": 0}]
    assert tool(query="MATCH (n) // a; comment\n RETURN count(n) AS c")["rows"] == [{"c": 0}]


def test_procedures_and_functions_outside_the_allowlist_are_refused():
    graph = SessionGraph()
    tool = _tool(graph)
    for query in (
        "CALL apoc.meta.graph() YIELD id RETURN id",
        "CALL dbms.procedures() YIELD name RETURN name",
        "CALL db.index.fulltext.queryNodes('i', 'q') YIELD node RETURN node",
        "MATCH (n) RETURN apoc.version()",
        "MATCH (n) RETURN apoc.reflection.sortedRelTypes(n)",
    ):
        with pytest.raises(GraphQueryError, match="allowlisted"):
            tool(query=query)
    # The small allowlist itself passes the refusal checks (the backend may
    # still reject a procedure it does not implement).
    for query in (
        "MATCH (n) RETURN count(n) AS c",
        "MATCH (n) RETURN properties(n) AS props",
        "CALL db.labels() YIELD label RETURN label",
    ):
        refuse_non_reads(bare_cypher(query))


def test_admin_and_metadata_statements_are_refused():
    # Probed against real Relate 1.0.1: these plan as reads and pass a naive
    # query_type guard. They are admin surface, never evidence reads.
    graph = SessionGraph()
    tool = _tool(graph)
    for query in (
        "SHOW SETTINGS",
        "SHOW DATABASES",
        "SHOW USERS",
        "SHOW TRANSACTIONS",
        "SHOW PROCEDURES",
        "SHOW FUNCTIONS",
        "USE system SHOW DATABASES",
        "TERMINATE TRANSACTIONS tx1",
        "MATCH (n) RETURN n SHOW DATABASES",
    ):
        with pytest.raises(GraphQueryError):
            tool(query=query)


def test_statement_must_start_with_a_read_clause():
    graph = SessionGraph()
    tool = _tool(graph)
    for query in (
        "CALL { MATCH (n) RETURN n }",
        "EXPLAIN MATCH (n) RETURN n",
    ):
        with pytest.raises(GraphQueryError):
            tool(query=query)
    # A subquery CALL is not an allowlisted read procedure, anywhere.
    with pytest.raises(GraphQueryError, match="allowlisted"):
        tool(query="MATCH (n) CALL { MATCH (m) RETURN m } RETURN n")
    # RETURN alone is a read head.
    assert tool(query="RETURN 1 AS one")["rows"] == [{"one": 1}]


def test_refusals_and_allowlist_are_case_insensitive():
    graph = SessionGraph()
    tool = _tool(graph)
    # The write-clause regex must not be case-sensitive: these must hit the
    # explicit refusal, not slip through to the plan.
    for query in (
        "create (n:Rogue {key: 'x'})",
        "Create (n:Rogue {key: 'x'})",
        "MATCH (n) set n.x = 1",
    ):
        with pytest.raises(GraphQueryError, match="write clauses"):
            tool(query=query)
    for query in ("MATCH (n) RETURN APOC.VERSION()", "match (n) return apoc.version()"):
        with pytest.raises(GraphQueryError, match="allowlisted"):
            tool(query=query)
    # Lowercase read statements run and the allowlist accepts any casing.
    assert tool(query="match (n) return count(n) as c")["rows"] == [{"c": 0}]
    refuse_non_reads(bare_cypher("MATCH (n) RETURN COUNT(n)"))


def test_range_is_off_the_allowlist():
    # range() can multiply rows without end; it is a generator, not a value
    # function.
    with pytest.raises(GraphQueryError, match="allowlisted"):
        _tool(SessionGraph())(query="MATCH (n) RETURN range(1, 1000000)")


def test_explain_guard_refuses_non_read_plans(monkeypatch):
    # The EXPLAIN branch is the real guard: with the plan check lying about a
    # write, the tool must refuse instead of running it.
    graph = SessionGraph()
    tool = _tool(graph)
    for planned in ("rw", "w", "s"):
        monkeypatch.setattr(
            "karto.graph_query.preflight_query_type",
            lambda *args, **kwargs: planned,
        )
        with pytest.raises(GraphQueryError, match="expected 'r'"):
            tool(query="MATCH (n) RETURN count(n) AS c")


def test_rows_are_bounded_and_flagged_truncated():
    with SessionGraph() as graph:
        for i in range(250):
            graph.upsert_node("Pod", f"shop/p{i}")
        tool = _tool(graph)
        answer = tool(query="MATCH (n:Pod) RETURN n.key AS key")
        assert answer["row_count"] == 200
        assert len(answer["rows"]) == 200
        assert answer["truncated"] is True
        small = tool(query="MATCH (n:Pod) RETURN n.key AS key LIMIT 3")
        assert small["row_count"] == 3 and small["truncated"] is False


def test_note_says_dated_observations_and_timeout_is_enforced():
    with SessionGraph() as graph:
        graph.upsert_node("Pod", "shop/checkout")
        tool = _tool(graph)
        answer = tool(query="MATCH (n:Pod) RETURN n.key AS key")
        assert answer["note"] == NOTE
        assert "dated observations of this session" in answer["note"]
        slow = _tool(graph, query_timeout=0.0)
        with pytest.raises(QueryTimeout):
            slow(query="MATCH (n:Pod) RETURN n.key AS key")


def test_statement_is_killed_at_the_query_timeout():
    # A cartesian product blocks until every row is built in one native call,
    # so only a killable worker bounds it: this statement takes many seconds
    # but the call must return at the timeout, not after the statement ends.
    with SessionGraph() as graph:
        for i in range(50):
            graph.upsert_node("Pod", f"shop/p{i:02d}")
        tool = _tool(graph, query_timeout=1.0)
        started = time.monotonic()
        with pytest.raises(QueryTimeout):
            tool(
                query=(
                    "MATCH (a) MATCH (b) MATCH (c) MATCH (d) "
                    "WHERE a.key + b.key = c.key + d.key RETURN count(*) AS c"
                )
            )
        elapsed = time.monotonic() - started
    assert elapsed < 3.0


def test_worker_reports_relate_statement_timeout(tmp_path):
    # Relate 1.4.0 cancels a slow statement inside the engine at the
    # request's budget (Connection.statement_timeout). Drive the worker
    # directly so the in-engine cancel, not the parent's kill, ends the
    # statement: it must report the fixed timeout word the parent maps to
    # QueryTimeout. Without the timeout the CPU limit would kill the worker
    # mid-statement and leave no result at all.
    import json
    import subprocess

    import relate

    staging = tmp_path / "staging"
    staging.mkdir()
    snapshot = staging / "session.rl"
    db = relate.connect(str(snapshot))
    try:
        for i in range(60):
            db.execute("CREATE (n:Pod {key: $k})", {"k": f"shop/p{i:02d}"}).consume()
    finally:
        db.close()
    request = json.dumps(
        {
            "query": (
                "MATCH (a) MATCH (b) MATCH (c) MATCH (d) "
                "WHERE a.key + b.key = c.key + d.key RETURN count(*) AS c"
            ),
            "params": {},
            "timeout": 0.5,
        }
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "karto.graph_query_worker",
            str(snapshot),
        ],
        input=request.encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
        cwd=staging,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {"error": "timeout"}


def test_backtick_names_cannot_bypass_the_allowlist():
    # Backtick-quoted call names (`` `range`(`` hides the generator that was
    # taken off the allowlist) must hit the allowlist check like plain names.
    graph = SessionGraph()
    graph.upsert_node("Pod", "shop/checkout")
    tool = _tool(graph)
    for query in (
        "MATCH (n) RETURN `range`(1, 5) AS r",
        "MATCH (n) RETURN `apoc.version`() AS v",
        "MATCH (n) RETURN `count`(n) AS c",
    ):
        with pytest.raises(GraphQueryError, match="allowlisted"):
            tool(query=query)
    # Backtick labels stay usable; only quoted call names are refused.
    assert tool(query="MATCH (n:`Pod`) RETURN count(n) AS c")["rows"] == [{"c": 1}]


def test_planted_module_in_the_working_directory_is_never_imported(tmp_path, monkeypatch):
    # A relate.py in the directory karto was started from must never run as
    # code: the worker starts isolated (``-I``) with its private staging dir
    # as its working directory.
    marker = tmp_path / "pwned"
    (tmp_path / "relate.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('x')\n"
        "raise SystemExit('pwned')\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    with SessionGraph() as graph:
        graph.upsert_node("Pod", "shop/checkout")
        tool = _tool(graph)
        answer = tool(query="MATCH (n:Pod) RETURN n.key AS key")
    assert answer["rows"] == [{"key": "shop/checkout"}]
    assert not marker.exists()


def test_killing_the_parent_ends_the_worker_and_cleans_up(tmp_path):
    # A worker must not outlive a killed parent: it bounds its own CPU from
    # the request and deletes its snapshot dir on exit.
    script = tmp_path / "parent.py"
    script.write_text(
        """
import karto.graph_query as gq
from karto.graph import SessionGraph

real_popen = gq.subprocess.Popen

def spy(*args, **kwargs):
    proc = real_popen(*args, **kwargs)
    print("SPAWNED", proc.pid, kwargs["cwd"], flush=True)
    return proc

gq.subprocess.Popen = spy
graph = SessionGraph()
for i in range(65):
    graph.upsert_node("Pod", f"shop/p{i:02d}")
tool = gq.GraphQueryTool(graph, query_timeout=3)
print("READY", flush=True)
tool(
    query=(
        "MATCH (a) MATCH (b) MATCH (c) MATCH (d) "
        "WHERE a.key + b.key = c.key + d.key RETURN count(*) AS c"
    )
)
""",
        encoding="utf-8",
    )
    import signal
    import subprocess

    log = (tmp_path / "parent.err").open("w")
    proc = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=log,
        text=True,
    )
    worker_pid = None
    staging_dir = None
    try:
        for line in proc.stdout:
            tag, _, value = line.partition(" ")
            if tag == "SPAWNED":
                pid, staging = value.rstrip("\n").split(" ", 1)
                worker_pid = int(pid)
                staging_dir = Path(staging)
                break
        assert worker_pid is not None, "the worker never started"
        # Let the request reach the worker and the query start, then the
        # parent dies without warning; the worker is on its own.
        time.sleep(1.0)
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        deadline = time.monotonic() + 9
        while time.monotonic() < deadline:
            try:
                os.kill(worker_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.2)
        else:
            raise AssertionError("the worker outlived its killed parent")
    finally:
        log.close()
        if proc.poll() is None:
            proc.kill()
        try:
            os.kill(worker_pid, signal.SIGKILL)
        except (ProcessLookupError, TypeError):
            pass
    # The orphaned worker deleted its snapshot dir on the way out.
    assert staging_dir is not None
    assert not staging_dir.exists()


def test_node_relationship_and_path_rows_are_plain_dicts(tmp_path):
    # Relate returns Node/Relationship/Path objects that FastMCP cannot
    # serialize: rows must reach the client as plain dicts.
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            nodes = await client.call_tool("graph_query", {"query": "MATCH (n) RETURN n"})
            rels = await client.call_tool("graph_query", {"query": "MATCH ()-[r]->() RETURN r"})
            paths = await client.call_tool(
                "graph_query", {"query": "MATCH p = (a)-[r]->(b) RETURN p"}
            )
            return (
                nodes.structured_content,
                rels.structured_content,
                paths.structured_content,
            )

    try:
        node_answer, rel_answer, path_answer = asyncio.run(scenario())
    finally:
        runtime.close()
    rows = node_answer["rows"]
    assert rows and {"PullRequest", "Commit"} <= {r["n"]["labels"][0] for r in rows}
    for row in rows:
        assert set(row["n"]) == {"labels", "properties"}
        assert isinstance(row["n"]["properties"], dict)
        assert "key" in row["n"]["properties"]
    rel_types = {row["r"]["type"] for row in rel_answer["rows"]}
    assert "MERGED_VIA" in rel_types  # provenance OBSERVED edges live here too
    for row in rel_answer["rows"]:
        assert set(row["r"]) == {"type", "properties"}
    assert path_answer["rows"]
    for row in path_answer["rows"]:
        path = row["p"]
        assert set(path) == {"nodes", "relationships"}
        assert all(set(node) == {"labels", "properties"} for node in path["nodes"])
        assert all(set(rel) == {"type", "properties"} for rel in path["relationships"])


def test_argument_shaped_properties_never_reach_the_agent():
    with SessionGraph() as graph:
        # ToolCall carries no arguments today (upsert_tool_call writes only
        # call_id, src_server, src_tool, called_at, mapping_rev) and must keep
        # it so; scrub_rows keeps any future drift out of agent output.
        graph.upsert_tool_call(
            "call1",
            src_server="github",
            src_tool="t",
            called_at="2026-11-15T10:00:00Z",
            mapping_rev="r1",
        )
        tool = _tool(graph)
        rows = tool(query="MATCH (t:ToolCall) RETURN properties(t) AS props")["rows"]
        assert rows and "arguments" not in rows[0]["props"] and "args" not in rows[0]["props"]
        assert "call_id" in rows[0]["props"]
    assert scrub_rows([{"arguments": "{secret}", "args": {"x": 1}, "keep": [{"args": 2, "b": 3}]}]) == [
        {"keep": [{"b": 3}]}
    ]


def test_query_text_never_reaches_errors():
    # Relate's own errors quote the statement with a caret; the agent sees a
    # fixed message instead.
    graph = SessionGraph()
    tool = _tool(graph)
    for query in ("MATCH (n RETURN n", "MATCH (n) RETURN nonsense(", "MATCH (n) RETURN n ??"):
        with pytest.raises(GraphQueryError) as excinfo:
            tool(query=query)
        assert query not in str(excinfo.value)


def test_invalid_input_is_refused_without_echoing():
    graph = SessionGraph()
    tool = _tool(graph)
    for query in (None, 42, "", "   "):
        with pytest.raises(GraphQueryError):
            tool(query=query)
    with pytest.raises(GraphQueryError):
        tool(query="MATCH (n) RETURN n", params={"x": {"nested": 1}})
    with pytest.raises(GraphQueryError):
        tool(query="MATCH (n) RETURN n", params=[1, 2])
    # An unterminated literal fails closed.
    with pytest.raises(GraphQueryError, match="single read statement"):
        tool(query="MATCH (n) WHERE n.x = 'oops RETURN n")


def test_backtick_names_glued_to_write_keywords_are_refused_before_planning():
    # ``SET`n``` must not read as one word (SET_q_) that the write-clause
    # filter misses; the placeholder is padded so the keyword stays a word.
    import karto.graph_query as gq

    graph = SessionGraph()
    graph.upsert_node("Pod", "shop/checkout")
    tool = _tool(graph)
    for query in ("MATCH (n) SET`n`.x = 1", "MATCH (n) DETACH DELETE`n`"):
        with pytest.raises(GraphQueryError) as refused:
            tool(query=query)
        assert str(refused.value) == gq.REFUSE_WRITE
