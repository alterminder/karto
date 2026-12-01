"""Relate operations the proxy needs.

Node identity is ``(label, key)`` everywhere: upserts, relationship endpoints
and path start/end. A natural key is only unique within its node type, so a
tag ``a1b2c3d`` and a commit ``a1b2c3d`` are two distinct nodes.

Writes are MERGE-style so that the mapper can replay the same tool result
without duplicating records. Edges carry an append-only ``call_ids`` list
because a relationship cannot be the target of another relationship.
Edges written with a ``rule`` also accumulate a de-duplicated ``rules``
list; ``basis`` and ``match`` keep the first producer's facts (later
producers only add their rule id to ``rules``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping

import relate

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

OBSERVED = "OBSERVED"

_RESERVED_PROPS = frozenset({"key", "call_ids"})
_RESERVED_EDGE_PROPS = _RESERVED_PROPS | frozenset({"rules", "basis", "match"})


def _checked_name(value: str, kind: str) -> str:
    if not _NAME_RE.match(value):
        raise ValueError(f"invalid {kind} name: {value!r}")
    return value


def _checked_props(
    props: Mapping[str, Any] | None,
    extra: Mapping[str, Any],
    *,
    reserved_props: frozenset[str] = _RESERVED_PROPS,
) -> dict[str, Any]:
    combined = {**(props or {}), **extra}
    reserved = reserved_props.intersection(combined)
    if reserved:
        raise ValueError(f"reserved property names: {sorted(reserved)}")
    return combined


@dataclass(frozen=True)
class PathEdge:
    """One relationship with its stored endpoints, independent of traversal."""

    type: str
    from_label: str
    from_key: str
    to_label: str
    to_key: str
    call_ids: list[str] = field(default_factory=list)
    # Epoch seconds of the newest call that saw this edge; 0.0 when unknown.
    # Derived from call_ids, so it is not part of the edge's identity.
    observed_at: float = field(default=0.0, compare=False)


@dataclass(frozen=True)
class PathResult:
    """One shortest path: traversal-ordered nodes plus stored-direction edges."""

    node_keys: list[str] = field(default_factory=list)
    node_labels: list[str] = field(default_factory=list)
    edges: list[PathEdge] = field(default_factory=list)
    alternatives: list[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.node_keys)


def path_tie_rank(
    path: PathResult,
) -> tuple[int, list[float], str, list[tuple[str, str]], list[tuple[str, ...]]]:
    """Tie-break key for equal-hop shortest paths (smaller wins).

    1. Lineage tier:
       - 0: running-image lineage (through ``ImageTag`` or ``ImageDigest``,
         not config lineage)
       - 1: other paths (neither running-image nor config lineage)
       - 2: config lineage (through ``Application`` or ``SYNCED_FROM``)
    2. Newest observation: edge by edge from the start, the edge seen most
       recently wins, so a re-read record's current link beats its old one.
    3. Lexicographically smallest end key.
    4. Full node sequence and stored-edge sequence so the choice never
       depends on database or fetch order.
    """
    labels = set(path.node_labels)
    edge_types = {edge.type for edge in path.edges}
    is_config = "SYNCED_FROM" in edge_types or "Application" in labels
    is_image = "ImageTag" in labels or "ImageDigest" in labels
    if is_image and not is_config:
        tier = 0
    elif is_config:
        tier = 2
    else:
        tier = 1
    end_key = path.node_keys[-1] if path.node_keys else ""
    nodes = list(zip(path.node_labels, path.node_keys))
    edges = [
        (edge.type, edge.from_label, edge.from_key, edge.to_label, edge.to_key)
        for edge in path.edges
    ]
    recency = [-edge.observed_at for edge in path.edges]
    return (tier, recency, end_key, nodes, edges)


class ReadOnlyViolation(RuntimeError):
    """A statement planned as a write was rejected before execution."""


class SessionGraph:
    """A Relate store for one session; ``:memory:`` or a ``.rl`` file."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or ":memory:"
        self._db = relate.connect(self.path)

    @property
    def db(self) -> relate.Connection:
        return self._db

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "SessionGraph":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def upsert_node(
        self,
        label: str,
        key: str,
        props: Mapping[str, Any] | None = None,
        **extra: Any,
    ) -> None:
        label = _checked_name(label, "label")
        props = _checked_props(props, extra)
        self._db.execute(
            f"MERGE (n:`{label}` {{key: $key}}) SET n += $props",
            {"key": key, "props": props},
        ).consume()

    def upsert_edge(
        self,
        from_label: str,
        from_key: str,
        to_label: str,
        to_key: str,
        rel_type: str,
        call_id: str,
        props: Mapping[str, Any] | None = None,
        *,
        rule: str | None = None,
        basis: str | None = None,
        match: str | None = None,
        **extra: Any,
    ) -> None:
        from_label = _checked_name(from_label, "label")
        to_label = _checked_name(to_label, "label")
        rel_type = _checked_name(rel_type, "relationship type")
        props = _checked_props(props, extra, reserved_props=_RESERVED_EDGE_PROPS)
        rule_set = ""
        params: dict[str, Any] = {
            "from_key": from_key,
            "to_key": to_key,
            "call_id": call_id,
            "props": props,
        }
        if rule is not None:
            # ``rules`` accumulates without duplicates; ``basis``/``match``
            # are first-wins so a mixed record+join edge keeps its first
            # producer's facts and every rule id stays listed.
            rule_set = """
                r.rules = CASE WHEN $rule IN coalesce(r.rules, [])
                          THEN r.rules
                          ELSE coalesce(r.rules, []) + [$rule] END,
                r.basis = coalesce(r.basis, $basis),
                r.match = coalesce(r.match, $match),
            """
            params.update(rule=rule, basis=basis, match=match)
        self._db.execute(
            f"""
            MATCH (a:`{from_label}` {{key: $from_key}})
            MATCH (b:`{to_label}` {{key: $to_key}})
            MERGE (a)-[r:`{rel_type}`]->(b)
            SET r.call_ids = coalesce(r.call_ids, []) + [$call_id],
                {rule_set}
                r += $props
            """,
            params,
        ).consume()

    def upsert_tool_call(
        self,
        call_id: str,
        *,
        src_server: str,
        src_tool: str,
        called_at: str,
        mapping_rev: str,
        src_gateway: str | None = None,
    ) -> None:
        self.upsert_node(
            "ToolCall",
            call_id,
            {
                "call_id": call_id,
                "src_server": src_server,
                "src_tool": src_tool,
                "called_at": called_at,
                "mapping_rev": mapping_rev,
                **({"src_gateway": src_gateway} if src_gateway else {}),
            },
        )

    def observe(self, call_id: str, label: str, key: str) -> None:
        label = _checked_name(label, "label")
        self._db.execute(
            f"""
            MATCH (t:ToolCall {{key: $call_id}})
            MATCH (n:`{label}` {{key: $key}})
            MERGE (t)-[r:OBSERVED]->(n)
            SET r.call_ids = coalesce(r.call_ids, []) + [$call_id]
            """,
            {"call_id": call_id, "key": key},
        ).consume()

    def shortest_path(
        self,
        start_label: str,
        start_key: str,
        *,
        end_label: str,
        end_key: str | None = None,
        max_hops: int = 6,
    ) -> PathResult:
        """Shortest non-OBSERVED path, ranking equal-hop lineage before endpoints."""
        path, _, _ = bounded_shortest_path(
            self._db,
            start_label,
            start_key,
            end_label=end_label,
            end_key=end_key,
            max_hops=max_hops,
        )
        return path

    def run_read_only(
        self, query: str, params: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Plan first, run only if Relate reports ``query_type == 'r'``."""
        return read_only_rows(self._db, query, params)

    def node_keys(self, label: str) -> list[str]:
        label = _checked_name(label, "label")
        rows = self._db.execute(
            f"MATCH (n:`{label}`) RETURN n.key AS key ORDER BY n.key"
        ).fetchall()
        return [row["key"] for row in rows]


def preflight_query_type(
    db: relate.Connection, query: str, params: Mapping[str, Any] | None = None
) -> str:
    """Read the plan-time ``query_type`` (r/w/rw/s) without running the query."""
    cursor = db.execute(f"EXPLAIN {query}", dict(params or {}))
    cursor.fetchall()
    return cursor.consume().query_type


def read_only_rows(
    db: relate.Connection, query: str, params: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Plan first, run only if Relate reports ``query_type == 'r'``."""
    planned = preflight_query_type(db, query, params)
    if planned != "r":
        raise ReadOnlyViolation(f"statement planned as {planned!r}, expected 'r'")
    return [dict(row) for row in db.execute(query, dict(params or {})).fetchall()]


def node_neighbors(
    db: relate.Connection,
    node: tuple[str, str],
    cap: int | None = None,
) -> list[tuple[tuple[str, str], PathEdge]]:
    """Read-only non-OBSERVED neighbours of ``node`` with stored edge directions."""
    label, key = node
    label = _checked_name(label, "label")
    rows = read_only_rows(
        db,
        f"""
        MATCH (a:`{label}` {{key: $key}})-[r]-(b)
        WHERE type(r) <> '{OBSERVED}'
        RETURN labels(b)[0] AS label, b.key AS key, type(r) AS type,
               labels(startNode(r))[0] AS from_label, startNode(r).key AS from_key,
               labels(endNode(r))[0] AS to_label, endNode(r).key AS to_key,
               coalesce(r.call_ids, []) AS call_ids
        """
        + (f" LIMIT {int(cap)}" if cap is not None else ""),
        {"key": key},
    )
    times = _call_times(db, {call for row in rows for call in row["call_ids"]})
    return [
        (
            (row["label"], row["key"]),
            PathEdge(
                type=row["type"],
                from_label=row["from_label"],
                from_key=row["from_key"],
                to_label=row["to_label"],
                to_key=row["to_key"],
                call_ids=list(row["call_ids"]),
                observed_at=max((times.get(c, 0.0) for c in row["call_ids"]), default=0.0),
            ),
        )
        for row in rows
    ]


def _call_times(db: relate.Connection, call_ids: set[str]) -> dict[str, float]:
    """Epoch seconds of each ToolCall's called_at; unparseable times are left out."""
    if not call_ids:
        return {}
    rows = read_only_rows(
        db,
        "MATCH (c:ToolCall) WHERE c.key IN $ids RETURN c.key AS id, c.called_at AS at",
        {"ids": sorted(call_ids)},
    )
    times = {}
    for row in rows:
        try:
            times[row["id"]] = datetime.fromisoformat(row["at"]).timestamp()
        except (TypeError, ValueError):
            pass
    return times


def _reconstruct_path(
    target: tuple[str, str],
    parents: Mapping[tuple[str, str], tuple[tuple[str, str], PathEdge] | None],
) -> PathResult:
    nodes: list[tuple[str, str]] = []
    edges: list[PathEdge] = []
    node: tuple[str, str] | None = target
    while node is not None:
        nodes.append(node)
        parent = parents[node]
        if parent is None:
            break
        previous, edge = parent
        edges.append(edge)
        node = previous
    nodes.reverse()
    edges.reverse()
    return PathResult(
        node_keys=[key for _, key in nodes],
        node_labels=[label for label, _ in nodes],
        edges=edges,
    )


# (node label, edge in, edge out) a path never takes. DEPLOYS is
# namespace-wide: in from one Pod and out to another would link two pods that
# only share a namespace and hand one the other's image and commit.
_NO_PASS_THROUGH = frozenset({("Application", "DEPLOYS", "DEPLOYS")})


def _extend_path(
    previous: tuple[str, str],
    neighbour: tuple[str, str],
    edge: PathEdge,
    parents: Mapping[tuple[str, str], tuple[tuple[str, str], PathEdge] | None],
) -> PathResult:
    prefix = _reconstruct_path(previous, parents)
    return PathResult(
        node_keys=[*prefix.node_keys, neighbour[1]],
        node_labels=[*prefix.node_labels, neighbour[0]],
        edges=[*prefix.edges, edge],
    )


def bounded_shortest_path(
    db: relate.Connection,
    start_label: str,
    start_key: str,
    *,
    end_label: str,
    end_key: str | None = None,
    max_hops: int = 6,
    neighbors_fn: Callable[
        [relate.Connection, tuple[str, str]],
        list[tuple[tuple[str, str], PathEdge]],
    ]
    | None = None,
    check_deadline: Callable[[], None] | None = None,
) -> tuple[
    PathResult,
    dict[tuple[str, str], tuple[tuple[str, str], PathEdge] | None],
    dict[tuple[str, str], list[tuple[tuple[str, str], PathEdge]]],
]:
    """Rank equal-depth candidates before retaining one parent per node."""
    start_label = _checked_name(start_label, "label")
    end_label = _checked_name(end_label, "label")
    if not isinstance(max_hops, int) or max_hops < 1:
        raise ValueError("max_hops must be a positive integer")
    fetch_neighbors = neighbors_fn or node_neighbors
    start = (start_label, start_key)
    parents: dict[tuple[str, str], tuple[tuple[str, str], PathEdge] | None] = {
        start: None
    }
    adjacency: dict[
        tuple[str, str], list[tuple[tuple[str, str], PathEdge]]
    ] = {}
    frontier = [start]
    hops = 0
    while frontier and hops < max_hops:
        hops += 1
        level_candidates: dict[tuple[str, str], list[PathResult]] = {}
        for node in frontier:
            if check_deadline is not None:
                check_deadline()
            neighbours = fetch_neighbors(db, node)
            if check_deadline is not None:
                check_deadline()
            adjacency[node] = neighbours
            arrived = parents[node]
            for neighbour, edge in neighbours:
                if neighbour in parents:
                    continue
                if arrived is not None and (node[0], arrived[1].type, edge.type) in _NO_PASS_THROUGH:
                    continue
                candidate = _extend_path(node, neighbour, edge, parents)
                level_candidates.setdefault(neighbour, []).append(candidate)
        if not level_candidates:
            break
        next_frontier: list[tuple[str, str]] = []
        target_paths: list[PathResult] = []
        for neighbour, paths in level_candidates.items():
            best = min(paths, key=path_tie_rank)
            previous = (best.node_labels[-2], best.node_keys[-2])
            parents[neighbour] = (previous, best.edges[-1])
            next_frontier.append(neighbour)
            if neighbour[0] == end_label and (
                end_key is None or neighbour[1] == end_key
            ):
                target_paths.append(best)
        if target_paths:
            target_paths.sort(key=path_tie_rank)
            winner = target_paths[0]
            alternatives = [path.node_keys[-1] for path in target_paths[1:]]
            return (
                PathResult(
                    node_keys=winner.node_keys,
                    node_labels=winner.node_labels,
                    edges=winner.edges,
                    alternatives=alternatives,
                ),
                parents,
                adjacency,
            )
        frontier = sorted(next_frontier)
    return PathResult(), parents, adjacency
