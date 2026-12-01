"""The local, read-only ``graph_query`` tool.

One Cypher read statement over the session graph. Refused before planning:
admin and metadata statements, multi-statement input, write clauses,
``LOAD CSV``, and every CALL or function outside the small value-only
allowlist below. The plan must read (the EXPLAIN guard, graph.py) and then the
statement runs in a killable worker process against a snapshot export of the
session graph (``graph_query_worker.py``), killed at the query timeout:
relate materialises a result in one native call, so on the event loop an
unbounded statement would freeze the proxy. The worker caps its rows before
they leave the child. Rows are plain dicts — nodes keep labels and scrubbed
properties, relationships their type, paths their nodes and relationships —
and never carry argument-shaped properties: the ``ToolCall`` schema holds no
arguments and must keep it so. No error ever echoes the statement. The answer
says the rows are dated observations of this session, never current state.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping

import relate

from .graph import preflight_query_type
from .graph_tools import DEFAULT_QUERY_TIMEOUT, QueryTimeout
from .views import VIEWS

MAX_ROWS = 200

WORKER = "karto.graph_query_worker"

NOTE = (
    "rows are dated observations of this session graph, not current state"
)

# Value-only functions and read-only introspection procedures; everything
# else (apoc.*, dbms.*, anything that could reach the network or the file
# system, and generators such as range()) is refused before the plan is even
# requested. Matching is case-insensitive, so the names are stored lowercase.
ALLOWED_FUNCTIONS = frozenset(
    name.lower()
    for name in """
    abs all any avg ceil coalesce collect count elementId endNode exists floor
    head id keys labels last left length max min nodes none properties
    relationships replace reverse right round single size split startNode
    substring sum tail toBoolean toFloat toInteger toLower toString toUpper
    trim type
    """.split()
)
ALLOWED_PROCEDURES = frozenset(
    {"db.labels", "db.propertyKeys", "db.relationshipTypes"}
)

# A statement starts with a read clause; admin and metadata statements plan
# as reads in Relate 1.0.1 and are refused by name instead.
_HEADS = frozenset({"MATCH", "OPTIONAL", "WITH", "UNWIND", "RETURN", "CALL"})
_HEAD_RE = re.compile(r"\s*([A-Za-z_]+)")
_ADMIN = re.compile(r"\b(?:USE|SHOW|TERMINATE)\b", re.IGNORECASE)

# Words that may be followed by a parenthesised expression without being a
# function call (``MATCH (n)``, ``RETURN (a + b)``, ``CASE WHEN x THEN (y)``).
_KEYWORDS = frozenset(
    """
    ALL AND ANY AS ASC ASCENDING BY CASE COMMIT CREATE DELETE DESC DESCENDING
    DETACH DISTINCT DROP ELSE END EXISTS FOREACH FROM IN IS LIMIT LOAD MATCH
    MERGE NOT NULL ON OPTIONAL OR ORDER REMOVE RETURN SET SKIP START THEN UNION
    UNWIND USING WHEN WHERE WITH XOR YIELD
    """.split()
)

_WRITE_CLAUSE = re.compile(
    r"\b(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE|DROP|FOREACH|LOAD)\b",
    re.IGNORECASE,
)
_CALL = re.compile(r"\bCALL\b", re.IGNORECASE)
_ALLOWED_CALL = re.compile(
    r"\bCALL\s+(?:"
    + "|".join(re.escape(name) for name in sorted(ALLOWED_PROCEDURES))
    + r")\s*\(",
    re.IGNORECASE,
)
_INVOCATION = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)\s*\("
)

REFUSE_STATEMENT = "query must be a single read statement"
REFUSE_MULTI = "multi-statement input is refused"
REFUSE_WRITE = "write clauses are refused; this proxy is read-only"
REFUSE_CALL = "only allowlisted read functions and procedures may be called"
REFUSE_ADMIN = "admin and metadata statements are refused"
REFUSE_HEAD = (
    "the statement must start with MATCH, OPTIONAL, WITH, UNWIND or RETURN"
)
REFUSE_FAILED = "the statement could not be planned or run"

GRAPH_QUERY_ARGS_ERROR = (
    "graph_query takes query (a single read-only Cypher statement) with "
    "optional params (a mapping of parameter names to scalar values), or "
    "view (a named read-only view: " + ", ".join(VIEWS) + ")"
)


class GraphQueryError(ValueError):
    """The query was refused or could not run. The input is never echoed."""


def bare_cypher(query: str) -> str:
    """The query's structure with string literals, backtick names and
    comments blanked, so the refusal checks below see no content. Fails
    closed on an unterminated literal or comment."""
    out = []
    i, n = 0, len(query)
    while i < n:
        ch = query[i]
        if ch in "'\"`":
            quote = ch
            i += 1
            closed = False
            while i < n:
                if ch != "`" and query[i] == "\\":
                    i += 2
                    continue
                if query[i] == quote:
                    if ch != "`" and query[i + 1 : i + 2] == quote:
                        i += 2  # a doubled quote is an escaped quote
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise GraphQueryError(REFUSE_STATEMENT)
            # A backtick name becomes a placeholder identifier, not a space:
            # `` `apoc.f`() `` must still meet the allowlist check and be
            # refused. String literals and comments stay blanked.
            out.append(" _q_ " if quote == "`" else " ")
        elif query.startswith("//", i):
            end = query.find("\n", i)
            i = n if end < 0 else end
        elif query.startswith("/*", i):
            end = query.find("*/", i + 2)
            if end < 0:
                raise GraphQueryError(REFUSE_STATEMENT)
            i = end + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def refuse_non_reads(bare: str) -> None:
    """Refuse admin statements, multi-statement input, write clauses and
    anything callable outside the allowlists, from the literal-blanked query
    text. All keyword matching is case-insensitive."""
    for position, char in enumerate(bare):
        # Trailing semicolons are fine; anything after a ';' is a second
        # statement (comment and string content is already blanked out).
        if char == ";" and bare[position + 1 :].replace(";", "").strip():
            raise GraphQueryError(REFUSE_MULTI)
    if _ADMIN.search(bare):
        raise GraphQueryError(REFUSE_ADMIN)
    if _WRITE_CLAUSE.search(bare):
        raise GraphQueryError(REFUSE_WRITE)
    # CALL appears only as an allowlisted read procedure: a subquery CALL or
    # a stray CALL is refused wherever it stands.
    if _CALL.search(_ALLOWED_CALL.sub(" ", bare)):
        raise GraphQueryError(REFUSE_CALL)
    head = _HEAD_RE.match(bare)
    word = head.group(1).upper() if head else ""
    if word not in _HEADS:
        raise GraphQueryError(REFUSE_HEAD)
    if word == "CALL" and not _ALLOWED_CALL.match(bare):
        raise GraphQueryError(REFUSE_CALL)
    for match in _INVOCATION.finditer(bare):
        name = match.group(1)
        if "." not in name and name.upper() in _KEYWORDS:
            continue
        allowed = ALLOWED_PROCEDURES if "." in name else ALLOWED_FUNCTIONS
        if name.lower() not in allowed:
            raise GraphQueryError(REFUSE_CALL)


# -- rows as plain JSON values --------------------------------------------

_ARG_KEYS = frozenset({"arguments", "args"})


def plain(value: Any) -> Any:
    """One row value as a plain JSON value. Relate hands back Node,
    Relationship and Path objects that no JSON encoder accepts: a node keeps
    its labels and scrubbed properties, a relationship its type and scrubbed
    properties, a path its nodes and relationships. Argument-shaped property
    keys are dropped anywhere: ``ToolCall`` carries no arguments and must keep
    it so."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if k not in _ARG_KEYS}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    properties = getattr(value, "properties", None)
    if isinstance(properties, dict):
        if getattr(value, "labels", None) is not None:  # a relate Node
            return {"labels": list(value.labels), "properties": plain(properties)}
        if getattr(value, "type", None) is not None:  # a relate Relationship
            return {"type": value.type, "properties": plain(properties)}
    if getattr(value, "nodes", None) is not None and getattr(
        value, "relationships", None
    ) is not None:  # a relate Path
        return {
            "nodes": [plain(node) for node in value.nodes],
            "relationships": [plain(rel) for rel in value.relationships],
        }
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def scrub_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows to the agent as plain, scrubbed JSON values."""
    return [plain(row) for row in rows]


# -- snapshot export ------------------------------------------------------


def export_snapshot(db: relate.Connection, target: Path) -> None:
    """A closed single-file copy of the session graph (nodes, edges with
    their stored properties and call receipts) for the query worker. The
    worker reads this dated copy, never the live session graph."""
    nodes = db.execute(
        "MATCH (n) RETURN labels(n)[0] AS label, properties(n) AS props"
    ).fetchall()
    edges = db.execute(
        """
        MATCH (a)-[r]->(b)
        RETURN labels(a)[0] AS from_label, a.key AS from_key,
               labels(b)[0] AS to_label, b.key AS to_key,
               type(r) AS type, properties(r) AS props
        """
    ).fetchall()
    writer = relate.connect(str(target))
    try:
        for row in nodes:
            props = dict(row["props"])
            writer.execute(
                f"MERGE (n:`{row['label']}` {{key: $key}}) SET n += $props",
                {"key": props.get("key"), "props": props},
            ).consume()
        for row in edges:
            writer.execute(
                f"""
                MATCH (a:`{row['from_label']}` {{key: $from_key}})
                MATCH (b:`{row['to_label']}` {{key: $to_key}})
                MERGE (a)-[r:`{row['type']}`]->(b)
                SET r += $props
                """,
                {
                    "from_key": row["from_key"],
                    "to_key": row["to_key"],
                    "props": dict(row["props"]),
                },
            ).consume()
    finally:
        writer.close()


class GraphQueryTool:
    """One read-only Cypher tool bound to a session graph."""

    def __init__(
        self,
        graph: Any,
        mapper: Any = None,
        *,
        query_timeout: float = DEFAULT_QUERY_TIMEOUT,
    ) -> None:
        self.graph = graph
        self.mapper = mapper
        self.query_timeout = query_timeout

    def __call__(
        self,
        query: Any = None,
        params: Mapping[str, Any] | None = None,
        view: Any = None,
    ) -> dict[str, Any]:
        if view is not None:
            if not isinstance(view, str) or view not in VIEWS:
                raise GraphQueryError(
                    "unknown view; valid views: " + ", ".join(VIEWS)
                )
            if query is not None:
                raise GraphQueryError("pass either query or view, not both")
            if params is not None:
                raise GraphQueryError("a named view takes no params")
            query = VIEWS[view].cypher
        if not isinstance(query, str) or not query.strip():
            raise GraphQueryError(
                "query must be a non-empty string, or pass a named view"
            )
        if params is not None and (
            not isinstance(params, dict)
            or not all(isinstance(name, str) and _scalar(value) for name, value in params.items())
        ):
            raise GraphQueryError(
                "params must map parameter names to scalar values"
            )
        refuse_non_reads(bare_cypher(query))
        deadline = time.monotonic() + self.query_timeout
        self._check_deadline(deadline)
        planned = self._preflight(query, params)
        if planned != "r":
            # The same guard as every other graph read (graph.py): a plan that
            # is not a pure read never runs.
            raise GraphQueryError(f"statement planned as {planned!r}, expected 'r'")
        result = self._run_isolated(query, params, deadline)
        answer = {
            "rows": result["rows"],
            "row_count": result["row_count"],
            "truncated": result["truncated"] or bool(self.mapper and self.mapper.truncated),
            "note": NOTE,
        }
        if view is not None:
            answer["view"] = view
            answer["cypher"] = VIEWS[view].cypher
        return answer

    def _preflight(self, query: str, params: Mapping[str, Any] | None) -> str:
        try:
            return preflight_query_type(self.graph.db, query, params)
        except GraphQueryError:
            raise
        except Exception:
            # Relate's planning errors quote the statement with a caret; the
            # agent sees one fixed message instead (nothing echoes query text).
            raise GraphQueryError(REFUSE_FAILED) from None

    def _run_isolated(
        self, query: str, params: Mapping[str, Any] | None, deadline: float
    ) -> dict[str, Any]:
        """One killable worker per statement, over a snapshot export.

        The worker is killed at the deadline: relate builds a result in one
        native call, so only a killable process bounds a runaway statement.
        The worker also sets Relate's statement timeout from the request, so
        a statement cancelled inside the engine reports the same timeout.
        The statement travels on stdin (never argv), stderr is dropped, and
        the rows are capped again before they are returned. The worker
        bounds its own CPU and deletes its snapshot dir as soon as its
        read-only open has loaded it, so it cannot outlive a killed parent or
        leave an evidence copy behind; cleanup here tolerates the missing
        dir."""
        with tempfile.TemporaryDirectory(
            prefix="karto-graph-query-", ignore_cleanup_errors=True
        ) as staging:
            snapshot = Path(staging) / "session.rl"
            export_snapshot(self.graph.db, snapshot)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise QueryTimeout(f"query timed out after {self.query_timeout:g}s")
            request = json.dumps(
                {
                    "query": query,
                    "params": dict(params or {}),
                    "timeout": self.query_timeout,
                }
            ).encode()
            proc = subprocess.Popen(
                # Isolated (-I) with the private staging dir as its working
                # directory: nothing in the directory karto was started from
                # (a planted relate.py or json.py) is ever importable.
                [sys.executable, "-I", "-m", WORKER, str(snapshot)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=staging,
            )
            try:
                out, _ = proc.communicate(request, timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise QueryTimeout(
                    f"query timed out after {self.query_timeout:g}s"
                ) from None
        try:
            payload = json.loads(out)
        except Exception:
            raise GraphQueryError(REFUSE_FAILED) from None
        if isinstance(payload, dict) and payload.get("error") == "timeout":
            raise QueryTimeout(f"query timed out after {self.query_timeout:g}s")
        rows = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise GraphQueryError(REFUSE_FAILED)
        rows = rows[:MAX_ROWS]
        return {
            "rows": rows,
            "row_count": len(rows),
            "truncated": bool(payload.get("truncated")),
        }

    def _check_deadline(self, deadline: float) -> None:
        # Cooperative granularity as in graph_tools: the guard phases are our
        # own bounded code; the statement itself is killed by the worker.
        if time.monotonic() > deadline:
            raise QueryTimeout(f"query timed out after {self.query_timeout:g}s")


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def register_graph_query(proxy: Any, tool: GraphQueryTool) -> Any:
    """Register ``graph_query`` as a local tool (no upstream prefix, so the
    recorder treats it as local; the write policy exempts it only as this
    function object)."""

    @proxy.tool(
        name="graph_query",
        description=(
            "Read-only Cypher over this session's graph. One statement "
            "starting with MATCH, OPTIONAL, WITH, UNWIND or RETURN only: "
            "admin and metadata statements (SHOW, USE, TERMINATE), write "
            "clauses, multi-statement input, LOAD CSV and any CALL or "
            "function outside a small read allowlist are refused, and the "
            "plan must read (EXPLAIN query_type 'r') before it runs. The "
            "statement runs against a dated snapshot export of the session "
            "graph in a killable worker, killed at the query timeout; rows "
            "are plain dicts and at most 200 (truncated true past that), "
            "returned with a note that they are dated observations of this "
            "session, not current state. Prefer graph_path or "
            "graph_neighbours; use this for ad-hoc reads they cannot "
            "express. Never repeat an unchanged query. Named views: pass "
            "view instead of query to run a saved read-only lens and get "
            "its Cypher text back with the rows — cross-server-links "
            "(edges from cross-call join rules plus their end nodes), "
            "what-each-call-saw (each tool call grouped with the records "
            "it observed), unlinked-records (records with no edge other "
            "than OBSERVED: the data gaps), change-chain (ImageTag, "
            "Commit, PullRequest and GitOps Freight/Stage/Application "
            "records and the edges among them)."
        ),
    )
    async def graph_query(
        query: str | None = None,
        params: dict[str, Any] | None = None,
        view: str | None = None,
    ) -> dict:
        # Async so FastMCP runs it on the event-loop thread that owns the
        # thread-affine Relate connection (the same thread the mapper writes on).
        return tool(query=query, params=params, view=view)

    return graph_query
