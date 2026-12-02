from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any, Iterable, Mapping

import relate

from .graph import (
    PathEdge,
    PathResult,
    SessionGraph,
    _checked_name,
    bounded_shortest_path,
    node_neighbors,
    read_only_rows,
)
from .mapper import Mapper, _REPO_KEY_SEPARATORS
from .redact import redact_text

DEFAULT_MAX_HOPS = 6
HARD_MAX_HOPS = 8
DEFAULT_QUERY_TIMEOUT = 2.0
MAX_START_CANDIDATES = 10
DEFAULT_NEIGHBOUR_DEPTH = 1
HARD_MAX_DEPTH = 2
DEFAULT_NEIGHBOUR_LIMIT = 25
HARD_MAX_LIMIT = 100

SELECTION_RULE = (
    "the longest chain from start toward the target (every step strictly "
    "closer to the target type in the join rules); ties: the last node "
    "closest to the target type, then the smallest chain (nodes by type and "
    "key), then the stable edge order"
)

_INFINITE = float("inf")


class QueryTimeout(RuntimeError):
    """The path query exceeded its configured timeout."""


class GraphPathError(ValueError):
    """The tool inputs were invalid."""


def parse_node_ref(value: Any, field: str) -> tuple[str, str]:
    if isinstance(value, dict):
        label, key = value.get("type"), value.get("key")
        if isinstance(label, str) and label and isinstance(key, str) and key:
            return label, key
    elif isinstance(value, str) and ":" in value:
        label, key = value.split(":", 1)
        if label and key:
            return label, key
    raise GraphPathError(f"{field} must be {{'type','key'}} or 'Type:key'")


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    # A timestamp without a usable timezone is unknown, never local time: mixing
    # naive and aware datetimes would raise when the path orders them.
    if parsed.tzinfo is None:
        return None
    return parsed


def _node_ref(label: str, key: str) -> dict[str, str]:
    return {"type": label, "key": key}


def _abbrev(value: str) -> str:
    return value if len(value) <= 24 else value[:7] + "\u2026"


def type_distances(pairs: Iterable[tuple[str, str]], target: str) -> dict[str, int]:
    adjacency: dict[str, set[str]] = {}
    for left, right in pairs:
        adjacency.setdefault(left, set()).add(right)
        adjacency.setdefault(right, set()).add(left)
    distances = {target: 0}
    frontier = [target]
    while frontier:
        following = []
        for node in frontier:
            for neighbour in adjacency.get(node, ()):
                if neighbour not in distances:
                    distances[neighbour] = distances[node] + 1
                    following.append(neighbour)
        frontier = following
    return distances


def select_partial(
    adjacency: Mapping[tuple[str, str], list[tuple[tuple[str, str], PathEdge]]],
    start: tuple[str, str],
    end_label: str,
    distances: Mapping[str, int],
    max_hops: int,
) -> tuple[list[tuple[str, str]], list[PathEdge]]:
    route_key: dict[
        tuple[tuple[str, str], int], tuple[list[tuple[str, str]], list[PathEdge]]
    ] = {}

    def rank(
        route: tuple[list[tuple[str, str]], list[PathEdge]],
    ) -> tuple[float, float, list[tuple[str, str]], list[tuple[str, ...]]]:
        nodes, edges = route
        return (
            -len(nodes),
            distances.get(nodes[-1][0], _INFINITE),
            nodes,
            [
                (edge.type, edge.from_label, edge.from_key, edge.to_label, edge.to_key)
                for edge in edges
            ],
        )

    def best(
        node: tuple[str, str], hops_left: int
    ) -> tuple[list[tuple[str, str]], list[PathEdge]]:
        key = (node, hops_left)
        if key not in route_key:
            candidates = [([node], [])]
            if hops_left > 0:
                here = distances.get(node[0], _INFINITE)
                for neighbour, edge in adjacency.get(node, []):
                    if distances.get(neighbour[0], _INFINITE) < here:
                        sub_nodes, sub_edges = best(neighbour, hops_left - 1)
                        candidates.append(([node] + sub_nodes, [edge] + sub_edges))
            route_key[key] = min(candidates, key=rank)
        return route_key[key]

    return best(start, max_hops)


_SHA_TYPES = {"Commit", "ImageTag"}
_SHA = re.compile(r"[0-9a-f]{8,64}")
# Characters kept verbatim inside a quoted Mermaid label; everything else
# (quotes, brackets, pipes, #, <, >, &, newlines, non-ASCII) becomes a Mermaid
# entity code ``#<codepoint>;``, so upstream keys cannot end the label or
# inject markup.
_MERMAID_SAFE = re.compile(r"[A-Za-z0-9 _.:/@+=,-]")
MAX_LABEL_CHARS = 80


def mermaid_text(value: Any, limit: int = MAX_LABEL_CHARS) -> str:
    text = str(value)
    if len(text) > limit:
        text = text[: limit - 1] + "\u2026"
    return "".join(ch if _MERMAID_SAFE.fullmatch(ch) else f"#{ord(ch)};" for ch in text)


def path_mermaid(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str:
    lines = ["flowchart LR"]
    ids: dict[tuple[str, str], str] = {}
    for index, node in enumerate(nodes):
        node_id = f"n{index}"
        ids[(node["type"], node["key"])] = node_id
        key = node["key"]
        if node["type"] == "Commit" and "@" in key:
            repo, _, sha = key.rpartition("@")
            key = f"{repo}@{sha[:7]}" if _SHA.fullmatch(sha) else key
        elif node["type"] == "ImageTag":
            repository, separator, tag = key.rpartition(":")
            if separator and _SHA.fullmatch(tag):
                key = f"{repository}:{tag[:7]}"
            elif _SHA.fullmatch(key):
                key = key[:7]
        label = mermaid_text(f"{node['type']} {key}")
        if node.get("time"):
            label += "<br/>" + mermaid_text(node["time"])
        lines.append(f'    {node_id}["{label}"]')
    for edge in edges:
        src = ids[(edge["from"]["type"], edge["from"]["key"])]
        dst = ids[(edge["to"]["type"], edge["to"]["key"])]
        arrow = "-.->" if "join_key" in edge else "-->"
        lines.append(f'    {src} {arrow}|"{mermaid_text(edge["type"])}"| {dst}')
    return "\n".join(lines)


class _GraphReads:
    def __init__(
        self,
        graph: SessionGraph,
        mapper: Mapper,
        *,
        query_timeout: float = DEFAULT_QUERY_TIMEOUT,
    ) -> None:
        self.graph = graph
        self.mapper = mapper
        self.query_timeout = query_timeout

    def _check_deadline(self, deadline: float) -> None:
        # Cooperative granularity: one native Relate lookup cannot be
        # interrupted and may overshoot the deadline until it returns.
        if time.monotonic() > deadline:
            raise QueryTimeout(f"query timed out after {self.query_timeout:g}s")

    def _check_type(self, label: str, field: str) -> None:
        try:
            _checked_name(label, "label")
        except ValueError:
            raise GraphPathError(
                f"{field} type is not a valid node type name"
            ) from None
        if label not in self.mapper.mappings.producers:
            raise GraphPathError(
                f"{field} type is not a node type in the mapping files"
            )

    def _node_exists(self, label: str, key: str) -> bool:
        rows = read_only_rows(
            self.graph.db,
            f"MATCH (n:`{label}` {{key: $key}}) RETURN n.key AS key",
            {"key": key},
        )
        return bool(rows)

    def _neighbors(
        self, db: relate.Connection, node: tuple[str, str], cap: int | None = None
    ) -> list[tuple[tuple[str, str], PathEdge]]:
        return node_neighbors(db, node, cap=cap)

    def _node(
        self, db: relate.Connection, label: str, key: str, deadline: float
    ) -> dict[str, Any]:
        rows = read_only_rows(
            db,
            f"MATCH (n:`{label}` {{key: $key}}) RETURN properties(n) AS props",
            {"key": key},
        )
        self._check_deadline(deadline)
        props = dict(rows[0]["props"]) if rows else {}
        props.pop("key", None)
        node: dict[str, Any] = {"type": label, "key": key}
        if "time" in props:
            node["time"] = props.pop("time")
        if "time_meaning" in props:
            node["time_meaning"] = props.pop("time_meaning")
        node["props"] = props
        return node

    def _edge(
        self, db: relate.Connection, edge: Any, deadline: float
    ) -> dict[str, Any]:
        rows = read_only_rows(
            db,
            f"""
            MATCH (a:`{edge.from_label}` {{key: $from_key}})
                  -[r:`{edge.type}`]->
                  (b:`{edge.to_label}` {{key: $to_key}})
            RETURN properties(r) AS props
            """,
            {"from_key": edge.from_key, "to_key": edge.to_key},
        )
        self._check_deadline(deadline)
        props = dict(rows[0]["props"]) if rows else {}
        call_ids = list(props.get("call_ids") or edge.call_ids)
        calls = []
        for call_id in call_ids:
            self._check_deadline(deadline)
            calls.append(self._tool_call(db, call_id, deadline))
        out: dict[str, Any] = {
            "type": edge.type,
            "from": _node_ref(edge.from_label, edge.from_key),
            "to": _node_ref(edge.to_label, edge.to_key),
            "call_ids": call_ids,
            "calls": calls,
        }
        if "join_key" in props:
            out["join_key"] = props["join_key"]
        if "join_value" in props:
            out["join_value"] = props["join_value"]
        for name in ("basis", "rules", "match"):
            if name in props:
                out[name] = props[name]
        return out

    def _tool_call(
        self, db: relate.Connection, call_id: str, deadline: float
    ) -> dict[str, Any]:
        rows = read_only_rows(
            db,
            "MATCH (t:ToolCall {key: $key}) RETURN properties(t) AS props",
            {"key": call_id},
        )
        self._check_deadline(deadline)
        props = dict(rows[0]["props"]) if rows else {}
        return {
            "call_id": call_id,
            "server": props.get("src_server"),
            "tool": props.get("src_tool"),
            "called_at": props.get("called_at"),
            "mapping_rev": props.get("mapping_rev"),
        }

    def _time_order(self, nodes: list[dict[str, Any]]) -> dict[str, Any]:
        timed = []
        for index, node in enumerate(nodes):
            parsed = _parse_time(node.get("time"))
            if parsed is not None:
                timed.append((parsed, index, node))
        timed.sort(key=lambda item: (item[0], item[1]))
        ordered = [
            {
                "type": node["type"],
                "key": node["key"],
                "time": node["time"],
                **({"time_meaning": node["time_meaning"]} if "time_meaning" in node else {}),
            }
            for _, _, node in timed
        ]
        pairs = []
        for left, right in zip(nodes, nodes[1:]):
            lt, rt = _parse_time(left.get("time")), _parse_time(right.get("time"))
            if lt is None or rt is None or lt == rt:
                order = "unknown"
            else:
                order = "before" if lt < rt else "after"
            pairs.append(
                {
                    "from": _node_ref(left["type"], left["key"]),
                    "to": _node_ref(right["type"], right["key"]),
                    "order": order,
                }
            )
        return {"nodes": ordered, "pairs": pairs}


class GraphPathTool(_GraphReads):
    def __init__(
        self,
        graph: SessionGraph,
        mapper: Mapper,
        ledger: Any = None,
        *,
        query_timeout: float = DEFAULT_QUERY_TIMEOUT,
        scope_manager: Any = None,
        routes: Any = None,
    ) -> None:
        super().__init__(graph, mapper, query_timeout=query_timeout)
        self.ledger = ledger
        self.scope_manager = scope_manager
        self.routes = routes

    def __call__(
        self,
        start: Any,
        end: Any = None,
        end_type: str | None = None,
        max_hops: int = DEFAULT_MAX_HOPS,
        question: str | None = None,
    ) -> dict[str, Any]:
        start_label, start_key = parse_node_ref(start, "start")
        if (end is None) == (end_type is None):
            raise GraphPathError("provide exactly one of end or end_type")
        if end is not None:
            end_label, end_key = parse_node_ref(end, "end")
        else:
            if not isinstance(end_type, str) or not end_type:
                raise GraphPathError("end_type must be a non-empty node type")
            end_label, end_key = end_type, None
        self._check_type(start_label, "start")
        self._check_type(end_label, "end")
        if not isinstance(max_hops, int) or max_hops < 1:
            raise GraphPathError("max_hops must be a positive integer")
        max_hops = min(max_hops, HARD_MAX_HOPS)
        redacted_question = (
            redact_text(question) if isinstance(question, str) else None
        )
        start_key = self._resolve_key(start_label, start_key)
        if end_key is not None:
            end_key = self._resolve_key(end_label, end_key)

        try:
            answer = self._execute(
                start_label, start_key, end_label, end_key, max_hops
            )
        except QueryTimeout as error:
            answer = {
                "found": False,
                "error": str(error),
                "nodes": [],
                "edges": [],
                "time_order": {"nodes": [], "pairs": []},
                "truncated": self.mapper.truncated,
                "summary": "no path linked: the query timed out",
                "hints": [],
            }

        if self.ledger is not None:
            ledger_answer = dict(answer)
            safe_start = self._ledger_key(start_label, start_key)
            safe_end = self._ledger_key(end_label, end_key) if end_key is not None else None
            if (
                not answer.get("found")
                and not answer.get("partial")
                and "error" not in answer
            ):
                ledger_answer["summary"] = (
                    f"no path linked from {start_label} {safe_start} to {end_label}"
                    + (f" {safe_end}" if safe_end else "")
                )
            self.ledger.record_answer(
                self.graph,
                ledger_answer,
                start=_node_ref(start_label, safe_start),
                end=(
                    _node_ref(end_label, safe_end)
                    if end_key is not None
                    else {"type": end_label}
                ),
                question=redacted_question,
            )
            if self.scope_manager is not None:
                self.scope_manager.answer_recorded()
        return answer

    def _ledger_key(self, label: str, key: str) -> str:
        if self._node_exists(label, key):
            return key
        return redact_text(key)


    def _resolve_key(self, label: str, key: str) -> str:
        if self._node_exists(label, key):
            return key
        separator = _REPO_KEY_SEPARATORS.get(label)
        if separator is None:
            return key
        rows = read_only_rows(
            self.graph.db, f"MATCH (n:`{label}`) RETURN n.key AS key"
        )
        matches = sorted(
            {row["key"] for row in rows if row["key"].endswith(separator + key)}
        )
        return matches[0] if len(matches) == 1 else key

    def _execute(
        self,
        start_label: str,
        start_key: str,
        end_label: str,
        end_key: str | None,
        max_hops: int,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + self.query_timeout
        return self._query(
            self.graph.db,
            start_label,
            start_key,
            end_label,
            end_key,
            max_hops,
            deadline,
        )

    def _query(
        self,
        db: relate.Connection,
        start_label: str,
        start_key: str,
        end_label: str,
        end_key: str | None,
        max_hops: int,
        deadline: float,
    ) -> dict[str, Any]:
        path, parents, adjacency = bounded_shortest_path(
            db,
            start_label,
            start_key,
            end_label=end_label,
            end_key=end_key,
            max_hops=max_hops,
            neighbors_fn=self._neighbors,
            check_deadline=lambda: self._check_deadline(deadline),
        )
        truncated = self.mapper.truncated
        if not path.found:
            self._check_deadline(deadline)
            start_exists = self._node_exists(start_label, start_key)
            if start_exists:
                hints = self._hints(db, start_label, start_key, deadline)
                for hint in list(hints):
                    if not isinstance(hint.get("type"), str):
                        continue
                    suggestion = self._past_suggestion(
                        start_label, start_key, hint["type"]
                    )
                    if suggestion is not None and suggestion not in hints:
                        hints.append(suggestion)
            else:
                hints = self._start_hints(db, start_label, start_key)
                suggestion = self._past_suggestion(start_label, start_key)
                if suggestion is not None:
                    hints.append(suggestion)
            self._check_deadline(deadline)
            summary = (
                f"no path linked from {start_label} {start_key} to "
                f"{end_label}" + (f" {end_key}" if end_key else "")
            )
            answer: dict[str, Any] = {
                "found": False,
                "nodes": [],
                "edges": [],
                "time_order": {"nodes": [], "pairs": []},
                "truncated": truncated,
                "summary": summary,
                "hints": hints,
            }
            if start_exists:
                partial = self._partial(
                    db, adjacency, (start_label, start_key), end_label, end_key,
                    max_hops, deadline,
                )
                answer["partial"] = partial
                answer["summary"] = partial["summary"]
            return answer

        nodes = []
        for label, key in zip(path.node_labels, path.node_keys):
            self._check_deadline(deadline)
            nodes.append(self._node(db, label, key, deadline))
        edges = []
        for edge in path.edges:
            self._check_deadline(deadline)
            edges.append(self._edge(db, edge, deadline))
        self._check_deadline(deadline)
        self._derive_image_tag_times(nodes, edges)
        events = self._attached_events(db, nodes, deadline)
        event_nodes = [event["node"] for event in events]
        event_edges = [event["edge"] for event in events]
        answer: dict[str, Any] = {
            "found": True,
            "nodes": nodes,
            "edges": edges,
            "time_order": self._time_order(nodes),
            "truncated": truncated,
            "summary": self._summary(nodes, edges),
            "hints": [],
            "mermaid": path_mermaid(nodes + event_nodes, edges + event_edges),
            "alternatives": list(path.alternatives),
        }
        if events:
            answer["events"] = events
        return answer


    def _summary(self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> str:
        chain = " -> ".join(f"{node['type']} {node['key']}" for node in nodes)
        return f"linked: {chain} ({len(nodes)} nodes, {len(edges)} hops)"

    def _attached_events(
        self,
        db: relate.Connection,
        nodes: list[dict[str, Any]],
        deadline: float,
    ) -> list[dict[str, Any]]:
        if not nodes:
            return []
        on_chain = {(node["type"], node["key"]) for node in nodes}
        endpoints: list[tuple[str, str]] = []
        for node in (nodes[0], nodes[-1]):
            ref = (node["type"], node["key"])
            if node["type"] == "Pod" and ref not in endpoints:
                endpoints.append(ref)
        joined: dict[tuple[str, str], PathEdge] = {}
        for pod in endpoints:
            self._check_deadline(deadline)
            for neighbour, edge in self._neighbors(db, pod):
                if neighbour[0] != "Event" or edge.type != "EVENT_ON":
                    continue
                if neighbour in on_chain or neighbour in joined:
                    continue
                joined[neighbour] = edge
        events = []
        for neighbour in sorted(joined):
            self._check_deadline(deadline)
            events.append(
                {
                    "node": self._node(db, neighbour[0], neighbour[1], deadline),
                    "edge": self._edge(db, joined[neighbour], deadline),
                }
            )
        return events

    def _derive_image_tag_times(
        self, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]
    ) -> None:
        by_ref = {(node["type"], node["key"]): node for node in nodes}
        resolved: dict[tuple[str, str], set[tuple[str, str]]] = {}
        for edge in edges:
            if edge["type"] != "RESOLVES_TO":
                continue
            a = (edge["from"]["type"], edge["from"]["key"])
            b = (edge["to"]["type"], edge["to"]["key"])
            if a[0] == "ImageTag" and b[0] == "ImageDigest":
                resolved.setdefault(a, set()).add(b)
            elif b[0] == "ImageTag" and a[0] == "ImageDigest":
                resolved.setdefault(b, set()).add(a)
        for node in nodes:
            if node["type"] != "ImageTag" or "time" in node:
                continue
            digests = resolved.get((node["type"], node["key"]))
            if not digests or len(digests) != 1:
                continue
            digest = by_ref.get(next(iter(digests)))
            if digest is not None and digest.get("time"):
                node["time"] = digest["time"]
                node["time_meaning"] = digest.get("time_meaning") or "created_at"


    def _partial(
        self,
        db: relate.Connection,
        adjacency: dict[tuple[str, str], list[tuple[tuple[str, str], PathEdge]]],
        start: tuple[str, str],
        end_label: str,
        end_key: str | None,
        max_hops: int,
        deadline: float,
    ) -> dict[str, Any]:
        distances = type_distances(self._join_pairs(), end_label)
        chain, chain_edges = select_partial(
            adjacency, start, end_label, distances, max_hops
        )
        nodes = []
        for label, key in chain:
            self._check_deadline(deadline)
            nodes.append(self._node(db, label, key, deadline))
        edges = []
        for chain_edge in chain_edges:
            self._check_deadline(deadline)
            edges.append(self._edge(db, chain_edge, deadline))
        self._check_deadline(deadline)
        self._derive_image_tag_times(nodes, edges)
        events = self._attached_events(db, nodes, deadline)
        event_nodes = [event["node"] for event in events]
        event_edges = [event["edge"] for event in events]
        missing = self._missing(
            db, chain[-1], end_label, end_key, distances, max_hops, deadline
        )
        summary = (
            "partial: "
            + " -> ".join(f"{label} {key}" for label, key in chain)
            + f" ({len(nodes)} nodes, {len(edges)} hops); stops at {missing['record']}"
        )
        partial: dict[str, Any] = {
            "nodes": nodes,
            "edges": edges,
            "time_order": self._time_order(nodes),
            "mermaid": path_mermaid(nodes + event_nodes, edges + event_edges),
            "summary": summary,
            "missing": missing,
        }
        if events:
            partial["events"] = events
        return partial

    def _join_pairs(self) -> list[tuple[str, str]]:
        return [
            (rule.from_label, rule.to_label)
            for mapping in self.mapper.mappings.servers.values()
            for rule in mapping.joins
            if self.mapper.join_can_match(rule)
        ]

    def _missing(
        self,
        db: relate.Connection,
        end_node: tuple[str, str],
        end_label: str,
        end_key: str | None,
        distances: Mapping[str, int],
        max_hops: int,
        deadline: float,
    ) -> dict[str, Any]:
        last_label, last_key = end_node
        from_ref = _node_ref(last_label, last_key)
        best: tuple[tuple[float, str, str], Any] | None = None
        for entry in self.mapper.dangling():
            self._check_deadline(deadline)
            if (entry.node_label, entry.node_key) != end_node:
                continue
            gap = distances.get(entry.missing_label, _INFINITE)
            if gap >= distances.get(last_label, _INFINITE):
                continue
            rank = (-gap, entry.missing_label, entry.missing_value)
            if best is None or rank < best[0]:
                best = (rank, entry)
        if best is not None:
            entry = best[1]
            record = f"{entry.missing_label} {_abbrev(entry.missing_value)}"
            return {
                "hint": f"{record} not fetched; {entry.produced_by} produces it",
                "record": record,
                "type": entry.missing_label,
                "value": entry.missing_value,
                "produced_by": entry.produced_by,
                "rule": entry.rule,
                "from": from_ref,
            }
        produced_by = self.mapper.mappings.producers.get(end_label, "unknown")
        if end_key is not None:
            safe_key = self._ledger_key(end_label, end_key)
            record = f"{end_label} {_abbrev(safe_key)}"
            value: str | None = safe_key
            self._check_deadline(deadline)
            if self._node_exists(end_label, end_key):
                hint = f"no path to {record} within {max_hops} hops"
            else:
                word = "SHA" if end_label in _SHA_TYPES else "key"
                hint = f"no {end_label} with this {word} in the fetched data"
        else:
            record = end_label
            value = None
            self._check_deadline(deadline)
            rows = read_only_rows(
                db, f"MATCH (n:`{end_label}`) RETURN n.key AS key LIMIT 1"
            )
            self._check_deadline(deadline)
            if rows:
                hint = f"no {end_label} within {max_hops} hops of the chain end"
            else:
                hint = f"{end_label} not fetched; {produced_by} produces it"
        out: dict[str, Any] = {
            "hint": hint,
            "record": record,
            "type": end_label,
            "produced_by": produced_by,
            "from": from_ref,
        }
        if value is not None:
            out["value"] = value
        return out


    def _past_suggestion(
        self, start_label: str, start_key: str, target_type: str | None = None
    ) -> dict[str, Any] | None:
        if self.routes is None:
            return None
        name = start_key.split("/", 1)[0] if start_label == "Alert" else None
        for group in self.routes.match(start_label, name):
            types, steps = list(group.types), list(group.steps)
            if target_type is not None:
                if target_type not in types or types.index(target_type) == 0:
                    continue
                index = types.index(target_type)
                if index - 1 >= len(steps):
                    continue
                next_type, step = target_type, steps[index - 1]
            elif len(types) > 1 and steps:
                next_type, step = types[1], steps[0]
            else:
                continue
            produced = step.get("produced_by") or []
            via = ", ".join(f"{server}/{tool}" for server, tool in produced) or "unknown tools"
            last_seen = group.last_seen or "unknown"
            return {
                "hint": (
                    f"suggestion from past routes, not a cause: next {next_type} via "
                    f"{via} (seen {group.count} times, last {last_seen[:10]}); "
                    "re-read current state"
                ),
                "past_route": {
                    "next_type": next_type,
                    "produced_by": produced,
                    "seen": group.count,
                    "last_seen": group.last_seen,
                },
                "suggestion": True,
            }
        return None

    def _reachable(
        self,
        db: relate.Connection,
        start_label: str,
        start_key: str,
        deadline: float,
    ) -> set[tuple[str, str]]:
        rows = read_only_rows(
            db,
            """
            MATCH (a)-[r]->(b)
            WHERE type(r) <> 'OBSERVED'
            RETURN labels(a)[0] AS from_label, a.key AS from_key,
                   labels(b)[0] AS to_label, b.key AS to_key
            """,
        )
        self._check_deadline(deadline)
        adjacency: dict[tuple[str, str], set[tuple[str, str]]] = {}
        for row in rows:
            a = (row["from_label"], row["from_key"])
            b = (row["to_label"], row["to_key"])
            adjacency.setdefault(a, set()).add(b)
            adjacency.setdefault(b, set()).add(a)
        start = (start_label, start_key)
        seen = {start}
        stack = [start]
        while stack:
            self._check_deadline(deadline)
            for neighbour in adjacency.get(stack.pop(), set()):
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        return seen

    def _start_hints(
        self, db: relate.Connection, label: str, key: str
    ) -> list[dict[str, Any]]:
        rows = read_only_rows(
            db, f"MATCH (n:`{label}`) RETURN n.key AS key ORDER BY n.key"
        )
        keys = [row["key"] for row in rows]
        needle = key.lower()
        keys = sorted(keys, key=lambda k: needle not in k.lower())[:MAX_START_CANDIDATES]
        produced_by = self.mapper.mappings.producers.get(label, "unknown")
        if not keys:
            text = (
                f"no {label} records in this session graph yet "
                f"(fetch them from {produced_by} first)"
            )
        else:
            text = (
                f"no {label} with that key in this session graph; call "
                "graph_path again with start set to one of: "
                + ", ".join(f"{label}:{k}" for k in keys)
            )
        return [
            {
                "hint": text,
                "candidates": [f"{label}:{k}" for k in keys],
                "produced_by": produced_by,
            }
        ]

    def _hints(
        self,
        db: relate.Connection,
        start_label: str,
        start_key: str,
        deadline: float,
    ) -> list[dict[str, str]]:
        reachable = self._reachable(db, start_label, start_key, deadline)
        hints = []
        for entry in self.mapper.dangling():
            self._check_deadline(deadline)
            if (entry.node_label, entry.node_key) not in reachable:
                continue
            hints.append(
                {
                    "hint": (
                        f"no {entry.missing_label} linked to "
                        f"{entry.node_label} {entry.node_key} "
                        "(record not fetched in this session)"
                    ),
                    "from": f"{entry.node_label} {entry.node_key}",
                    "type": entry.missing_label,
                    "rule": entry.rule,
                    "produced_by": entry.produced_by,
                }
            )
        return hints


GRAPH_PATH_ARGS_ERROR = (
    "graph_path takes start ('Type:key' or {type, key}), one of end (the same "
    "form) or end_type (a string), optional max_hops (an integer) and "
    "optional question (a string)"
)


def register_graph_path(proxy: Any, tool: GraphPathTool) -> Any:
    @proxy.tool(
        name="graph_path",
        description=(
            "Read-only shortest path over the session graph from start "
            "('Type:key') to end or to the nearest record of end_type, in both "
            "directions and never through OBSERVED edges. On equal-hop ties "
            "with end_type, prefers paths through the pod's running image "
            "(ImageTag/ImageDigest) over config lineage "
            "(Application/SYNCED_FROM), then smallest end key, and lists the "
            "other tied end keys in alternatives (pass end='Type:key' to "
            "inspect one). Reports records as "
            "linked, never as caused. A found or partial path has time_order "
            "(source times) and a mermaid flowchart to show the user. Events "
            "joined to a Pod endpoint (EVENT_ON) are attached under events with "
            "their receipts and shown in the diagram. Each edge carries "
            "`rules` (the mapping rules that made the link) and `match` "
            "(how the values matched). With no "
            "path it returns hints; when the start exists the answer also has "
            "partial: the longest chain toward the target (each step strictly "
            "closer to the target type in the join rules; ties: closest end, "
            "then stable) with its diagram and the first missing record named "
            "at its end — a gap in the fetched data, not evidence of absence. "
            "Fetch question-named records and their exact lineage "
            "before graph_path; call once, then retry only after a hinted fetch "
            "or named candidate correction. Keys: Pod:namespace/name, "
            "Alert:alertname/namespace/pod (get rule detail, not list summary), "
            "Commit:owner/repo@full-sha, PullRequest:owner/repo#number (the old "
            "short keys still resolve); Stage/Freight/Application:namespace/name. "
            "Never repeat an unchanged query after a not-found read or guess a link."
        ),
    )
    async def graph_path(
        start: dict[str, str] | str,
        end: dict[str, str] | None = None,
        end_type: str | None = None,
        max_hops: int = DEFAULT_MAX_HOPS,
        question: str | None = None,
    ) -> dict:
        # Async so FastMCP runs it on the event-loop thread that owns the
        # thread-affine Relate connection (the same thread the mapper writes on).
        return tool(
            start=start, end=end, end_type=end_type, max_hops=max_hops, question=question
        )

    return graph_path


class GraphNeighboursTool(_GraphReads):
    def __call__(
        self,
        record: Any,
        edge_types: Any = None,
        direction: str = "both",
        depth: int = DEFAULT_NEIGHBOUR_DEPTH,
        limit: int = DEFAULT_NEIGHBOUR_LIMIT,
    ) -> dict[str, Any]:
        label, key = parse_node_ref(record, "record")
        self._check_type(label, "record")
        if (
            isinstance(depth, bool)
            or not isinstance(depth, int)
            or not 1 <= depth <= HARD_MAX_DEPTH
        ):
            raise GraphPathError(f"depth must be an integer from 1 to {HARD_MAX_DEPTH}")
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= HARD_MAX_LIMIT
        ):
            raise GraphPathError(f"limit must be an integer from 1 to {HARD_MAX_LIMIT}")
        if direction not in ("out", "in", "both"):
            raise GraphPathError("direction must be 'out', 'in' or 'both'")
        types = self._check_edge_types(edge_types)
        deadline = time.monotonic() + self.query_timeout
        return self._neighbours(label, key, types, direction, depth, limit, deadline)

    @staticmethod
    def _check_edge_types(edge_types: Any) -> set[str] | None:
        if edge_types is None:
            return None
        if (
            not isinstance(edge_types, (list, tuple))
            or not edge_types
            or not all(isinstance(name, str) for name in edge_types)
        ):
            raise GraphPathError(
                "edge_types must be a non-empty list of relationship type names"
            )
        types = set()
        for name in edge_types:
            try:
                _checked_name(name, "relationship type")
            except ValueError:
                raise GraphPathError(
                    "edge_types must be relationship type names"
                ) from None
            types.add(name)
        return types

    def _neighbours(
        self,
        label: str,
        key: str,
        types: set[str] | None,
        direction: str,
        depth: int,
        limit: int,
        deadline: float,
    ) -> dict[str, Any]:
        record = (label, key)
        if not self._node_exists(label, key):
            self._check_deadline(deadline)
            return {
                "record": _node_ref(label, key),
                "depth": depth,
                "direction": direction,
                "neighbours": [],
                "truncated": self.mapper.truncated,
                "summary": (
                    f"no {label} with that key in this session graph "
                    "(fetch the record first)"
                ),
            }
        entries: dict[tuple[tuple[str, str], tuple[str, str]], dict[str, Any]] = {}
        order: list[tuple[tuple[str, str], tuple[str, str]]] = []
        seen_edges: set[tuple[Any, ...]] = set()
        first_level: list[tuple[str, str]] = []
        first_level_seen: set[tuple[str, str]] = set()
        truncated = False
        read_capped = False
        for level in range(1, depth + 1):
            frontier = [record] if level == 1 else list(first_level)
            for node in frontier:
                if truncated:
                    break
                self._check_deadline(deadline)
                links = sorted(
                    self._neighbors(self.graph.db, node, cap=HARD_MAX_LIMIT),
                    key=_link_rank,
                )
                if len(links) >= HARD_MAX_LIMIT:
                    read_capped = True
                self._check_deadline(deadline)
                for neighbour, edge in links:
                    if neighbour == record:
                        continue
                    if level > 1 and neighbour in first_level_seen:
                        continue
                    if not self._keep_edge(edge, node, types, direction):
                        continue
                    identity = (
                        neighbour,
                        edge.type,
                        edge.from_label,
                        edge.from_key,
                        edge.to_label,
                        edge.to_key,
                    )
                    if identity in seen_edges:
                        continue
                    slot = (neighbour, node)
                    entry = entries.get(slot)
                    if entry is None:
                        if len(entries) >= limit:
                            truncated = True
                            break
                        entry = self._entry(neighbour, node, level, deadline)
                        entries[slot] = entry
                        order.append(slot)
                        if level == 1 and neighbour not in first_level_seen:
                            first_level_seen.add(neighbour)
                            first_level.append(neighbour)
                    seen_edges.add(identity)
                    entry["edges"].append(self._edge_view(edge, node, deadline))
        nodes = [self._node(self.graph.db, label, key, deadline)]
        links_out = []
        seen_nodes = {record}
        seen_drawn: set[tuple[Any, ...]] = set()
        for slot in order:
            entry = entries[slot]
            node_view = entry["node"]
            ref = (node_view["type"], node_view["key"])
            if ref not in seen_nodes:
                seen_nodes.add(ref)
                nodes.append(node_view)
            for edge in entry["edges"]:
                drawn = (edge["type"], tuple(edge["from"].items()), tuple(edge["to"].items()))
                if drawn not in seen_drawn:
                    seen_drawn.add(drawn)
                    links_out.append(edge)
        answer: dict[str, Any] = {
            "record": _node_ref(label, key),
            "depth": depth,
            "direction": direction,
            "neighbours": [entries[slot] for slot in order],
            "truncated": truncated or read_capped or self.mapper.truncated,
            "summary": (
                f"{len(order)} linked record(s) within {depth} hop(s) of "
                f"{label} {key} ({len(links_out)} links)"
            ),
        }
        if types is not None:
            answer["edge_types"] = sorted(types)
        if order:
            answer["mermaid"] = path_mermaid(nodes, links_out)
        return answer

    def _entry(
        self,
        neighbour: tuple[str, str],
        source: tuple[str, str],
        level: int,
        deadline: float,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "node": self._node(self.graph.db, neighbour[0], neighbour[1], deadline),
            "depth": level,
            "edges": [],
        }
        if level > 1:
            entry["through"] = _node_ref(*source)
        return entry

    def _edge_view(
        self, edge: PathEdge, source: tuple[str, str], deadline: float
    ) -> dict[str, Any]:
        view = self._edge(self.graph.db, edge, deadline)
        out = (edge.from_label, edge.from_key) == source
        view["direction"] = "out" if out else "in"
        return view

    @staticmethod
    def _keep_edge(
        edge: PathEdge,
        source: tuple[str, str],
        types: set[str] | None,
        direction: str,
    ) -> bool:
        if types is not None and edge.type not in types:
            return False
        if direction != "both":
            out = (edge.from_label, edge.from_key) == source
            if (direction == "out") != out:
                return False
        return True


GRAPH_NEIGHBOURS_ARGS_ERROR = (
    "graph_neighbours takes record ('Type:key' or {type, key}), optional "
    "edge_types (a list of relationship type names), optional direction "
    "('out', 'in' or 'both'), optional depth (a positive integer, at most 2) "
    "and optional limit (a positive integer, at most 100)"
)


def _link_rank(
    item: tuple[tuple[str, str], PathEdge]
) -> tuple[Any, ...]:
    neighbour, edge = item
    return (
        neighbour,
        edge.type,
        edge.from_label,
        edge.from_key,
        edge.to_label,
        edge.to_key,
    )


def register_graph_neighbours(proxy: Any, tool: GraphNeighboursTool) -> Any:
    @proxy.tool(
        name="graph_neighbours",
        description=(
            "Read-only neighbours of one record in the session graph: the "
            "linked records with each edge's type and stored direction, join "
            "key/value, call receipts (call ids with server, tool and time) "
            "and source times, never through OBSERVED edges. Each edge "
            "carries `rules` (the mapping rules that made the link) and "
            "`match` (how the values matched). depth 1 (at most "
            "2; a depth-2 entry says which record it goes through); limit "
            "25 (at most 100), with truncated true when capped. Edges are "
            "linked, never caused; a missing link is a gap in the fetched "
            "data. Returns a mermaid diagram of the returned links."
        ),
    )
    async def graph_neighbours(
        record: dict[str, str] | str,
        edge_types: list[str] | None = None,
        direction: str = "both",
        depth: int = DEFAULT_NEIGHBOUR_DEPTH,
        limit: int = DEFAULT_NEIGHBOUR_LIMIT,
    ) -> dict:
        # Async so FastMCP runs it on the event-loop thread that owns the
        # thread-affine Relate connection (the same thread the mapper writes on).
        return tool(
            record=record,
            edge_types=edge_types,
            direction=direction,
            depth=depth,
            limit=limit,
        )

    return graph_neighbours