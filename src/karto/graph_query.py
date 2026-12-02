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
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise GraphQueryError(REFUSE_STATEMENT)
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
    for position, char in enumerate(bare):
        if char == ";" and bare[position + 1 :].replace(";", "").strip():
            raise GraphQueryError(REFUSE_MULTI)
    if _ADMIN.search(bare):
        raise GraphQueryError(REFUSE_ADMIN)
    if _WRITE_CLAUSE.search(bare):
        raise GraphQueryError(REFUSE_WRITE)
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


_ARG_KEYS = frozenset({"arguments", "args"})


def plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items() if k not in _ARG_KEYS}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    properties = getattr(value, "properties", None)
    if isinstance(properties, dict):
        if getattr(value, "labels", None) is not None:
            return {"labels": list(value.labels), "properties": plain(properties)}
        if getattr(value, "type", None) is not None:
            return {"type": value.type, "properties": plain(properties)}
    if getattr(value, "nodes", None) is not None and getattr(
        value, "relationships", None
    ) is not None:
        return {
            "nodes": [plain(node) for node in value.nodes],
            "relationships": [plain(rel) for rel in value.relationships],
        }
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def scrub_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [plain(row) for row in rows]


def export_snapshot(db: relate.Connection, target: Path) -> None:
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
        """The worker is killed at the deadline: relate builds a result in one
        native call, so only a killable process bounds a runaway statement."""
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
        if time.monotonic() > deadline:
            raise QueryTimeout(f"query timed out after {self.query_timeout:g}s")


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def register_graph_query(proxy: Any, tool: GraphQueryTool) -> Any:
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
