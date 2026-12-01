"""Phase 3 hook: export the current session graph as JSON.

The session viewer (Phase 3) will render this. It returns every node and edge
with its provenance, plus the most recent ``graph_path`` answer, so a viewer can
show the graph and the last answer side by side. It reads only already-redacted
graph properties; raw tool results never appear here.
"""

from __future__ import annotations

from typing import Any

from .config import ProxyRuntime
from .routes import route_shape


def session_snapshot(runtime: ProxyRuntime) -> dict[str, Any]:
    db = runtime.graph.db
    nodes = [
        {"labels": row["labels"], "props": row["props"]}
        for row in db.execute(
            "MATCH (n) RETURN labels(n) AS labels, properties(n) AS props"
        ).fetchall()
    ]
    edges = [
        {
            "type": row["type"],
            "from": {"type": row["from"], "key": row["from_key"]},
            "to": {"type": row["to"], "key": row["to_key"]},
            "props": row["props"],
        }
        for row in db.execute(
            """
            MATCH (a)-[r]->(b)
            RETURN type(r) AS type, labels(a)[0] AS from, a.key AS from_key,
                   labels(b)[0] AS to, b.key AS to_key, properties(r) AS props
            """
        ).fetchall()
    ]
    return {
        "schema_version": 1,
        "session_id": runtime.run_id,
        "nodes": nodes,
        "edges": edges,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "truncated": runtime.mapper.truncated,
        "join_stats": runtime.mapper.join_stats(),
        # Mapping-declared node types and their display labels (Cut 4c).
        "type_labels": {
            name: declared.label
            for mapping in runtime.mapper.mappings.servers.values()
            for name, declared in mapping.types.items()
            if declared.label
        },
        "last_answer": runtime.ledger.last_answer,
        # Cut 9: how many past runs hold this answer's route shape (routes.py).
        "seen_before": _seen_before(runtime),
        # Stage 2: the live fix scope (or null). Read-only.
        "fix_scope": runtime.fix_scope.status(),
        **(
            {"fixer_demo": runtime.fixer_demo}
            if getattr(runtime, "fixer_demo", None) is not None
            else {}
        ),
    }


def _seen_before(runtime: ProxyRuntime) -> int | None:
    index = getattr(runtime, "routes", None)
    last = runtime.ledger.last_answer
    if index is None or last is None:
        return None
    shape = route_shape(last)
    return index.count(shape) if shape is not None else None