"""The per-session evidence ledger.

The proxy is the only writer. Each ``graph_path`` answer appends one
``answer_path`` record to ``answers.jsonl`` and, when a path was found or the
answer is partial (``partial: true``: the reachable chain toward the target,
with its first missing record named), exports just that path (its nodes and
edges, their ``ToolCall`` nodes and ``OBSERVED`` edges, plus one ``LedgerMeta``
node) to a numbered ``path_NNNN.rl`` store. The SHA-256 is computed after the
file is closed. Only already-redacted graph properties and the redacted
question are written; raw tool results and the recorder history never reach
the ledger. Found and partial answers also append their route shape (shape
only, never record data) to ``routes.jsonl`` (routes.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from time import perf_counter
from pathlib import Path
from typing import Any

import relate

from .graph import SessionGraph
from .mapper import Mapper
from .redact import redact
from .routes import route_shape

# Bumped to 2 for repository-qualified Commit/PullRequest keys (config
# lineage): the record layout is unchanged, only key strings differ. Readers
# accept version 1 records (old short keys) as they were written.
SCHEMA_VERSION = 2
SUPPORTED_SCHEMA_VERSIONS = (1, SCHEMA_VERSION)


class EvidenceLedger:
    """One ledger directory per session: ``<root>/<run_uuid>/``."""

    def __init__(self, root: str | Path, session_id: str) -> None:
        self.session_id = session_id
        self.directory = Path(root) / session_id
        self._path_count = 0
        self._check_count = 0
        self._clock_origin = perf_counter()
        self.started_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        self._tool_counts: dict[tuple[str, str], int] = {}
        self._call_writer: ThreadPoolExecutor | None = None
        self._empty_tool_counts: dict[tuple[str, str], int] = {}
        # Only the most recent answer is kept in memory; answers.jsonl owns the
        # complete history, so a long-running serve cannot grow with each query.
        self._last_answer: dict[str, Any] | None = None
        self._last_action_check: dict[str, Any] | None = None

    # -- answer_path -----------------------------------------------------

    def record_answer(
        self,
        graph: SessionGraph,
        answer: dict[str, Any],
        *,
        start: dict[str, str],
        end: dict[str, Any],
        question: str | None,
    ) -> dict[str, Any]:
        filename = None
        digest = None
        partial = isinstance(answer.get("partial"), dict)
        # A partial answer carries its chain under ``partial``; found answers
        # carry theirs at the top level. Both export and record the chain.
        chain = answer["partial"] if partial else answer
        if answer.get("found") or partial:
            self._path_count += 1
            filename = f"path_{self._path_count:04d}.rl"
            self._export_path(graph, chain, self.directory / filename)
            digest = _sha256(self.directory / filename)

        record = {
            "schema_version": SCHEMA_VERSION,
            "record": "answer_path",
            "session_id": self.session_id,
            "session_started_at": self.started_at,
            "answered_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "question": question,
            "start": start,
            "end": end,
            "found": bool(answer.get("found")),
            "partial": partial,
            "truncated": bool(answer.get("truncated")),
            "time_order": chain.get("time_order", {"nodes": [], "pairs": []}),
            "path_subgraph_file": filename,
            "path_subgraph_sha256": digest,
            "hints": answer.get("hints", []),
            "nodes": [
                {"type": node["type"], "key": node["key"]}
                for node in chain.get("nodes", [])
            ],
            "hops": [
                {
                    "edge_type": edge["type"],
                    "from": edge["from"],
                    "to": edge["to"],
                    "join_key": edge.get("join_key"),
                    "join_value": edge.get("join_value"),
                    **{
                        name: edge[name]
                        for name in ("basis", "rules", "match")
                        if name in edge
                    },
                    "calls": edge.get("calls", []),
                }
                for edge in chain.get("edges", [])
            ],
            "summary": answer.get("summary"),
        }
        if partial:
            record["missing"] = chain.get("missing")
        if answer.get("alternatives"):
            record["alternatives"] = list(answer["alternatives"])
        events = chain.get("events", [])
        if events:
            record["events"] = [
                {
                    "node": {"type": event["node"]["type"], "key": event["node"]["key"]},
                    "edge": {
                        "edge_type": event["edge"]["type"],
                        "from": event["edge"]["from"],
                        "to": event["edge"]["to"],
                        "join_key": event["edge"].get("join_key"),
                        "join_value": event["edge"].get("join_value"),
                        **{
                            name: event["edge"][name]
                            for name in ("basis", "rules", "match")
                            if name in event["edge"]
                        },
                        "calls": event["edge"].get("calls", []),
                    },
                }
                for event in events
            ]
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "answers.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        # Cut 9: the route shape (never record data) for past_routes and the
        # graph_path suggestion, appended at answer time (routes.py).
        shape = route_shape(record)
        if shape is not None:
            with (self.directory / "routes.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(shape, sort_keys=True) + "\n")
        self._last_answer = record
        return record

    # -- path_subgraph.rl ------------------------------------------------

    def _export_path(
        self, graph: SessionGraph, answer: dict[str, Any], target: Path
    ) -> None:
        db = graph.db
        # Attached Events (joined to a Pod endpoint) freeze with the chain:
        # their nodes and EVENT_ON edges export like any path node/edge.
        events = answer.get("events", [])
        path_nodes = list(answer["nodes"]) + [event["node"] for event in events]
        path_edges = list(answer["edges"]) + [event["edge"] for event in events]
        node_props: dict[tuple[str, str], dict[str, Any]] = {}
        for node in path_nodes:
            rows = db.execute(
                f"MATCH (n:`{node['type']}` {{key: $key}}) RETURN properties(n) AS props",
                {"key": node["key"]},
            ).fetchall()
            props = dict(rows[0]["props"]) if rows else {}
            # Freeze the source time the answer reports. For an ImageTag this is
            # the time derived from its on-path ImageDigest, which is not a stored
            # property; the digest, RESOLVES_TO edge and registry receipt export
            # below as the evidence supporting it.
            if "time" in node:
                props["time"] = node["time"]
            if "time_meaning" in node:
                props["time_meaning"] = node["time_meaning"]
            node_props[(node["type"], node["key"])] = props

        edges: list[tuple[dict[str, Any], dict[str, Any]]] = []
        call_ids: set[str] = set()
        for edge in path_edges:
            rows = db.execute(
                f"""
                MATCH (a:`{edge['from']['type']}` {{key: $from_key}})
                      -[r:`{edge['type']}`]->
                      (b:`{edge['to']['type']}` {{key: $to_key}})
                RETURN properties(r) AS props
                """,
                {"from_key": edge["from"]["key"], "to_key": edge["to"]["key"]},
            ).fetchall()
            props = dict(rows[0]["props"]) if rows else {}
            edges.append((edge, props))
            call_ids.update(props.get("call_ids") or [])

        observed: list[tuple[str, str, str, list[str]]] = []
        for node in path_nodes:
            rows = db.execute(
                f"""
                MATCH (t:ToolCall)-[r:OBSERVED]->(n:`{node['type']}` {{key: $key}})
                RETURN t.key AS call_id, r.call_ids AS call_ids
                """,
                {"key": node["key"]},
            ).fetchall()
            for row in rows:
                observed.append(
                    (row["call_id"], node["type"], node["key"], list(row["call_ids"] or []))
                )
                call_ids.add(row["call_id"])

        tool_calls: dict[str, dict[str, Any]] = {}
        for call_id in sorted(call_ids):
            rows = db.execute(
                "MATCH (t:ToolCall {key: $key}) RETURN properties(t) AS props",
                {"key": call_id},
            ).fetchall()
            if rows:
                tool_calls[call_id] = dict(rows[0]["props"])

        target.parent.mkdir(parents=True, exist_ok=True)
        writer = relate.connect(str(target))
        try:
            for (label, key), props in node_props.items():
                writer.execute(
                    f"MERGE (n:`{label}` {{key: $key}}) SET n += $props",
                    {"key": key, "props": props},
                ).consume()
            for call_id, props in tool_calls.items():
                writer.execute(
                    "MERGE (t:ToolCall {key: $key}) SET t += $props",
                    {"key": call_id, "props": props},
                ).consume()
            writer.execute(
                "MERGE (m:LedgerMeta {key: 'ledger'}) SET m.schema_version = $version",
                {"version": SCHEMA_VERSION},
            ).consume()
            for edge, props in edges:
                writer.execute(
                    f"""
                    MATCH (a:`{edge['from']['type']}` {{key: $from_key}})
                    MATCH (b:`{edge['to']['type']}` {{key: $to_key}})
                    MERGE (a)-[r:`{edge['type']}`]->(b)
                    SET r.call_ids = $call_ids, r += $props
                    """,
                    {
                        "from_key": edge["from"]["key"],
                        "to_key": edge["to"]["key"],
                        "call_ids": props.get("call_ids") or [],
                        "props": {
                            k: v for k, v in props.items() if k != "call_ids"
                        },
                    },
                ).consume()
            for call_id, label, key, obs_call_ids in observed:
                if call_id not in tool_calls:
                    continue
                writer.execute(
                    f"""
                    MATCH (t:ToolCall {{key: $call_id}})
                    MATCH (n:`{label}` {{key: $key}})
                    MERGE (t)-[r:OBSERVED]->(n)
                    SET r.call_ids = $call_ids
                    """,
                    {"call_id": call_id, "key": key, "call_ids": obs_call_ids},
                ).consume()
        finally:
            writer.close()

    # -- session.json ----------------------------------------------------

    def write_session(
        self, *, previous_run_id: str, reason: str | None, trigger: str
    ) -> dict[str, Any]:
        """Link a reset session to the one it replaced (``reason`` is redacted)."""
        record = {
            "schema_version": SCHEMA_VERSION,
            "record": "session_reset",
            "session_id": self.session_id,
            "previous_run_id": previous_run_id,
            "trigger": trigger,
            "reason": reason,
            "reset_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / "session.json").write_text(
            json.dumps(record, sort_keys=True) + "\n", encoding="utf-8"
        )
        return record

    # -- write refusals --------------------------------------------------

    def record_refusal(self, refusal: Any) -> dict[str, Any]:
        """One ``write_refused`` record per refused upstream call.

        Only the proxy's own facts: call ID, server, the tool name when it is
        in the upstream inventory, the reason class and the time. Never the
        arguments.
        """
        record = {
            "schema_version": SCHEMA_VERSION,
            "record": "write_refused",
            "session_id": self.session_id,
            "call_id": refusal.call_id,
            "server": refusal.server,
            "tool": refusal.tool,
            "reason_class": refusal.reason,
            "kind": getattr(refusal, "kind", "tool"),
            "refused_at": refusal.refused_at,
            **({"src_gateway": refusal.gateway} if getattr(refusal, "gateway", None) else {}),
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "policy.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        return record

    # -- fix scope (stage 2) ----------------------------------------------

    def record_fix_scope(self, **fields: Any) -> dict[str, Any]:
        """One ``fix_scope`` record: when a scope is frozen (scope ID,
        generation, run ID, repository, path file and digest, nodes, allowed
        reads, expiry) and when it ends (how it ended)."""
        record = {
            "schema_version": SCHEMA_VERSION,
            "record": "fix_scope",
            "session_id": self.session_id,
            **fields,
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "policy.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        return record

    def record_action_check(
        self, payload: dict[str, Any]
    ) -> tuple[dict[str, Any], bytes]:
        """Write one digest-protected ``action_check_NNNN.json`` file and append
        its summary record (including ``check_file`` and ``check_sha256``) to
        ``policy.jsonl``."""
        self._check_count += 1
        filename = f"action_check_{self._check_count:04d}.json"
        canonical = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        digest = hashlib.sha256(canonical).hexdigest()
        self.directory.mkdir(parents=True, exist_ok=True)
        dir_fd = os.open(
            self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        try:
            fd = os.open(
                filename,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(canonical)
        finally:
            os.close(dir_fd)
        record = {
            **payload,
            "check_file": filename,
            "check_sha256": digest,
        }
        with (self.directory / "policy.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        self._last_action_check = record
        return record, canonical

    async def record_call(self, call: Any) -> None:
        if call.started_clock is None:
            return
        record = {
            "schema_version": SCHEMA_VERSION,
            "record": "call_pending",
            "session_id": self.session_id,
            "call_id": call.call_id,
            "server": redact(call.server),
            "tool": redact(call.tool),
            "started_at": call.called_at.isoformat().replace("+00:00", "Z"),
            "start_offset_ms": (call.started_clock - self._clock_origin) * 1000,
            "upstream_ms": call.upstream_ms,
            "upstream_error": call.upstream_error,
            "response_bytes": call.response_bytes,
            "response_tokens_estimate": call.response_bytes / 4 if call.response_bytes is not None else None,
        }
        if call.credentials is not None:
            record.update(upstream=redact(call.upstream), credentials=call.credentials)
        if self._call_writer is None:
            self._call_writer = ThreadPoolExecutor(max_workers=1)
        pending = self._call_writer.submit(
            self._append_call, record, call.started_clock, call.called_at
        )
        # Cancellation must not discard a queued timing record before finalization.
        await asyncio.shield(asyncio.wrap_future(pending))

    def _append_call(
        self, record: dict[str, Any], started_clock: float, called_at: datetime
    ) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "calls.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            # Include the ledger write; only this final timing annotation is outside the measurement.
            duration_ms = (perf_counter() - started_clock) * 1000
            record.update(
                record="tool_call",
                ended_at=(called_at + timedelta(milliseconds=duration_ms)).isoformat().replace("+00:00", "Z"),
                duration_ms=duration_ms,
                proxy_ms=duration_ms - record["upstream_ms"],
            )
            handle.write(json.dumps(record, sort_keys=True) + "\n")

    def count_tool_call(self, server: str, tool: str) -> None:
        pair = (redact(server), redact(tool))
        self._tool_counts[pair] = self._tool_counts.get(pair, 0) + 1

    def count_empty_result(self, server: str, tool: str) -> None:
        pair = (redact(server), redact(tool))
        self._empty_tool_counts[pair] = self._empty_tool_counts.get(pair, 0) + 1

    def write_checked(self, graph: SessionGraph) -> dict[str, Any]:
        from .evidence import read_run_timing

        if self._call_writer is not None:
            self._call_writer.shutdown(wait=True)
            self._call_writer = None
        record = {
            "timing": read_run_timing(self.directory),
            "schema_version": SCHEMA_VERSION,
            "record": "checked",
            "session_id": self.session_id,
            "started_at": self.started_at,
            "ended_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "node_counts": {
                row["label"]: row["count"]
                for row in graph.db.execute(
                    "MATCH (n) RETURN labels(n)[0] AS label, count(n) AS count"
                ).fetchall()
            },
            "tool_calls": [
                {"server": server, "tool": tool, "count": count}
                for (server, tool), count in sorted(self._tool_counts.items())
            ],
            "empty_tool_calls": [
                {"server": server, "tool": tool, "count": count}
                for (server, tool), count in sorted(self._empty_tool_counts.items())
            ],
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / "checked.json").write_text(
            json.dumps(record, sort_keys=True) + "\n", encoding="utf-8"
        )
        return record

    # -- join_stats ------------------------------------------------------

    def write_join_stats(self, mapper: Mapper) -> list[dict[str, Any]]:
        revisions: dict[str, str] = {}
        for mapping in mapper.mappings.servers.values():
            for rule in mapping.joins:
                revisions[rule.key] = mapping.revision
        stats = mapper.join_stats()
        records = []
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "join_stats.jsonl").open("w", encoding="utf-8") as handle:
            for rule_key, counts in stats.items():
                record = {
                    "schema_version": SCHEMA_VERSION,
                    "record": "join_stats",
                    "session_id": self.session_id,
                    "rule": rule_key,
                    "matched": counts["matched"],
                    "dangling": counts["dangling"],
                    "mapping_rev": revisions.get(rule_key),
                }
                handle.write(json.dumps(record, sort_keys=True) + "\n")
                records.append(record)
        return records

    @property
    def last_answer(self) -> dict[str, Any] | None:
        return self._last_answer

    @property
    def last_action_check(self) -> dict[str, Any] | None:
        return self._last_action_check


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()