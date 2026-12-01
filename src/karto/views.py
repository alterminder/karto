"""Named graph views ("lenses"): saved, read-only Cypher over the session graph.

Each view is a name, a one-line description and one Cypher read statement that
runs through the same read-only guard as every other graph read (graph.py /
graph_query.py). The Cypher text is the point: the MCP tool, the CLI, the live
viewer and the static replay all show it alongside the records it selects. Node
ids are ``Label:key`` and edge ids ``TYPE|FromLabel:from_key|ToLabel:to_key``,
the same shapes the viewer page uses.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import relate

from .graph import _checked_name, read_only_rows


@dataclass(frozen=True)
class View:
    description: str
    cypher: str


VIEWS: dict[str, View] = {
    "cross-server-links": View(
        "Edges created by cross-call join rules, with their end nodes",
        """
MATCH (a)-[r]->(b)
WHERE r.basis = 'join' OR r.join_key IS NOT NULL
RETURN labels(a)[0] AS from_type, a.key AS from_key,
       labels(b)[0] AS to_type, b.key AS to_key,
       type(r) AS edge_type, r.join_key AS join_key, r.join_value AS join_value
ORDER BY edge_type, from_type, from_key, to_type, to_key
""".strip(),
    ),
    "what-each-call-saw": View(
        "Each tool call grouped with the records it observed",
        """
MATCH (t:ToolCall)-[:OBSERVED]->(n)
RETURN t.key AS call_id, t.src_server AS server, t.src_tool AS tool,
       collect(labels(n)[0] + ':' + n.key) AS observed
ORDER BY call_id
""".strip(),
    ),
    "unlinked-records": View(
        "Records with no edge other than OBSERVED: the data gaps",
        """
MATCH (n)
WHERE labels(n)[0] <> 'ToolCall' AND labels(n)[0] <> 'LedgerMeta'
OPTIONAL MATCH (n)-[r]-() WHERE type(r) <> 'OBSERVED'
WITH n, count(r) AS links
WHERE links = 0
RETURN labels(n)[0] AS type, n.key AS key
ORDER BY type, key
""".strip(),
    ),
    "change-chain": View(
        "Change-lineage records (ImageTag, Commit, PullRequest, GitOps) and the edges among them",
        """
MATCH (n)
WHERE labels(n)[0] IN ['ImageTag', 'Commit', 'PullRequest', 'Freight', 'Stage', 'Application']
OPTIONAL MATCH (n)-[r]->(m)
WHERE type(r) <> 'OBSERVED' AND labels(m)[0] IN ['ImageTag', 'Commit', 'PullRequest', 'Freight', 'Stage', 'Application']
RETURN labels(n)[0] AS type, n.key AS key,
       collect(type(r) + '|' + labels(n)[0] + ':' + n.key + '|' + labels(m)[0] + ':' + m.key) AS edges
ORDER BY type, key
""".strip(),
    ),
}


def view_ids(name: str, rows: list[dict[str, Any]]) -> dict[str, list[str]]:
    """The node and edge ids one view's rows select, sorted and deduplicated.

    Rows are the plain dicts the read-only paths return (scalars and string
    lists only), so the ids derive from the returned fields, never from
    Relate object identity."""
    nodes: set[str] = set()
    edges: set[str] = set()
    for row in rows:
        if name == "cross-server-links":
            fr = f"{row['from_type']}:{row['from_key']}"
            to = f"{row['to_type']}:{row['to_key']}"
            nodes.update((fr, to))
            edges.add(f"{row['edge_type']}|{fr}|{to}")
        elif name == "what-each-call-saw":
            call = f"ToolCall:{row['call_id']}"
            nodes.add(call)
            for observed in row.get("observed") or []:
                if isinstance(observed, str):
                    nodes.add(observed)
                    edges.add(f"OBSERVED|{call}|{observed}")
        elif name == "unlinked-records":
            nodes.add(f"{row['type']}:{row['key']}")
        elif name == "change-chain":
            nodes.add(f"{row['type']}:{row['key']}")
            for edge in row.get("edges") or []:
                if isinstance(edge, str):
                    edges.add(edge)
    return {"nodes": sorted(nodes), "edges": sorted(edges)}


def list_views() -> list[dict[str, str]]:
    return [
        {"name": name, "description": view.description, "cypher": view.cypher}
        for name, view in VIEWS.items()
    ]


def compute_views(graph: Any) -> dict[str, dict[str, Any]]:
    """Run every view read-only against an in-memory ``SessionGraph`` for static export."""
    from .graph_query import bare_cypher, refuse_non_reads, scrub_rows

    out: dict[str, dict[str, Any]] = {}
    for name, view in VIEWS.items():
        refuse_non_reads(bare_cypher(view.cypher))
        rows = scrub_rows(read_only_rows(graph.db, view.cypher))
        out[name] = {
            "description": view.description,
            "cypher": view.cypher,
            **view_ids(name, rows),
        }
    return out


def _copy_verified_store(source: relate.Connection, target: Path) -> None:
    """Merge nodes and edges from one verified read-only store into ``target``,
    checking every label and relationship type before Cypher interpolation."""
    nodes = source.execute(
        "MATCH (n) RETURN labels(n)[0] AS label, properties(n) AS props"
    ).fetchall()
    edges = source.execute(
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
            label = row["label"]
            props = dict(row["props"])
            if not isinstance(label, str) or props.get("key") is None:
                continue
            label = _checked_name(label, "label")
            writer.execute(
                f"MERGE (n:`{label}` {{key: $key}}) SET n += $props",
                {"key": props["key"], "props": props},
            ).consume()
        for row in edges:
            from_label = row["from_label"]
            to_label = row["to_label"]
            rel_type = row["type"]
            if (
                not isinstance(from_label, str)
                or not isinstance(to_label, str)
                or not isinstance(rel_type, str)
                or row["from_key"] is None
                or row["to_key"] is None
            ):
                continue
            from_label = _checked_name(from_label, "label")
            to_label = _checked_name(to_label, "label")
            rel_type = _checked_name(rel_type, "relationship type")
            writer.execute(
                f"""
                MATCH (a:`{from_label}` {{key: $from_key}})
                MATCH (b:`{to_label}` {{key: $to_key}})
                MERGE (a)-[r:`{rel_type}`]->(b)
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


def run_view_over_run(
    root: str | Path, name: str, run_id: str | None = None
) -> dict[str, Any]:
    """One view over a recorded run's digest-verified path exports.

    A recorded run persists its graph as the numbered ``path_NNNN.rl`` stores
    its answers name; each file's bytes are read once without following
    symlinks, checked against the SHA-256 in ``answers.jsonl``, and staged in a
    private temporary directory so a swapped file is never re-opened. The view
    statement runs read-only through the same guard as ``graph_query``."""
    from .graph_query_worker import run as run_guarded_query
    from .incidents import (
        MAX_PATH_BYTES,
        MAX_PATH_TOTAL,
        MAX_PATHS,
        PATH_FILE,
        RUN_ID,
        _read,
        _records,
    )
    from .routes import run_directories

    if name not in VIEWS:
        raise ValueError("unknown view; valid views: " + ", ".join(VIEWS))
    root = Path(root)
    notes: list[str] = []
    if run_id is not None:
        if not RUN_ID.fullmatch(run_id):
            raise ValueError("run ID must be 32 lowercase UUID hex characters")
        directory = root / run_id
        if directory.is_symlink() or not directory.is_dir():
            raise FileNotFoundError(f"run not found: {run_id}")
    else:
        directories, notes = run_directories(root)
        if not directories:
            raise FileNotFoundError(f"no recorded runs under {root}")
        directory = directories[0]
    answers = _records(directory, "answers.jsonl", notes, lines=True, max_records=None)
    verified: list[tuple[str, bytes]] = []
    seen_files: set[str] = set()
    total_bytes = 0
    for answer in answers:
        if answer.get("record") != "answer_path" or not (
            answer.get("found") or answer.get("partial")
        ):
            continue
        filename = answer.get("path_subgraph_file")
        digest = answer.get("path_subgraph_sha256")
        if not isinstance(filename, str) or not PATH_FILE.fullmatch(filename):
            notes.append(f"{directory.name}: invalid path filename; skipped")
            continue
        if filename in seen_files:
            continue
        if len(verified) >= MAX_PATHS:
            notes.append(f"{directory.name}: path file limit reached; remaining skipped")
            break
        if not isinstance(digest, str):
            notes.append(f"{directory.name}: {filename}: missing digest; skipped")
            continue
        try:
            data = _read(
                directory, filename, min(MAX_PATH_BYTES, MAX_PATH_TOTAL - total_bytes)
            )
        except (OSError, ValueError):
            notes.append(f"{directory.name}: {filename}: missing or unreadable; skipped")
            continue
        if hashlib.sha256(data).hexdigest() != digest:
            notes.append(f"{directory.name}: {filename}: mismatch; skipped")
            continue
        seen_files.add(filename)
        total_bytes += len(data)
        verified.append((filename, data))
    if not verified:
        raise ValueError(f"run {directory.name} has no verified path exports")
    with tempfile.TemporaryDirectory(prefix="karto-views-") as tmp:
        tmp_path = Path(tmp)
        if len(verified) == 1:
            query_target = tmp_path / verified[0][0]
            query_target.write_bytes(verified[0][1])
        else:
            query_target = tmp_path / "combined.rl"
            for filename, data in verified:
                staged = tmp_path / filename
                staged.write_bytes(data)
                db = relate.connect(str(staged), read_only=True)
                try:
                    _copy_verified_store(db, query_target)
                finally:
                    db.close()
        db = relate.connect(str(query_target), read_only=True)
        try:
            result = run_guarded_query(db, VIEWS[name].cypher, {})
        finally:
            db.close()
    rows = result["rows"]
    return {
        "view": name,
        "description": VIEWS[name].description,
        "cypher": VIEWS[name].cypher,
        "run_id": directory.name,
        "path_files": [filename for filename, _ in verified],
        "rows": rows,
        "row_count": result["row_count"],
        "truncated": result["truncated"],
        **view_ids(name, rows),
        "notes": list(dict.fromkeys(notes)),
    }


def print_views(
    root: str | Path,
    name: str | None = None,
    *,
    run_id: str | None = None,
    as_json: bool = False,
) -> int:
    if name is None:
        if as_json:
            print(json.dumps({"views": list_views()}, sort_keys=True))
            return 0
        for view in list_views():
            print(view["name"])
            print("  " + view["description"])
            print(textwrap.indent(view["cypher"], "  "))
            print()
        return 0
    result = run_view_over_run(root, name, run_id)
    if as_json:
        print(json.dumps(result, sort_keys=True))
        return 0
    print(f"{name} — {result['description']}")
    print(
        f"run {result['run_id']} · verified path files: "
        + ", ".join(result["path_files"])
    )
    print(textwrap.indent(result["cypher"], "  "))
    print()
    for row in result["rows"]:
        print(json.dumps(row, sort_keys=True))
    if not result["rows"]:
        print("No matching records.")
    print(
        f"{len(result['rows'])} rows · {len(result['nodes'])} nodes · "
        f"{len(result['edges'])} edges"
    )
    if result.get("truncated"):
        print(
            f"Warning: partial result — truncated to first {result['row_count']} rows; "
            "additional matches may exist."
        )
    for note in result["notes"]:
        print(note, file=sys.stderr)
    return 0
