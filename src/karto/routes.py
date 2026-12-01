"""Route shapes from past incidents (Cut 9): shape only, never record data.

From each saved answer (found or partial) derive its route shape: the start
type and alert name (Alert starts only), the type sequence, the edge types and
join rules, the producing server/tool per step (from the call receipts), and
the hints met. No keys, pod names, SHAs or other record data ever enter a
shape. One ``route_shape`` record per answer is appended to the run's
``routes.jsonl`` (schema-versioned lines) at answer time.

``RoutesIndex`` reads every run's ``routes.jsonl`` at startup — bounded and
tolerant of corrupt lines — and powers the read-only ``past_routes`` tool and
the ``graph_path`` past-route suggestion. Lines on disk are untrusted: the
reader re-validates every field and rebuilds each shape from a whitelist, so
smuggled extra keys never survive a read. Past routes are suggestions, never
answers: a past link is not a cause and the current state must be re-read.
"""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROUTE_SCHEMA_VERSION = 1
ROUTES_FILE = "routes.jsonl"

RUN_ID = re.compile(r"[0-9a-f]{32}")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

# Read bounds: at most this many runs, records per run and fields per shape.
MAX_RUNS = 200
MAX_SCAN = 10000
MAX_FILE_BYTES = 1024 * 1024
MAX_ROUTES = 200
MAX_TYPES = 20
MAX_PRODUCERS = 10
MAX_HINTS = 10
MAX_TEXT = 200

TOP_ROUTES = 5
OTHER_ROUTES = 5

REMINDER = (
    "past links are not causes; re-read the current state before answering"
)

PAST_ROUTES_ARGS_ERROR = (
    "past_routes takes start_type (a node type name) and optional alert_name "
    "(a string)"
)


class PastRoutesError(ValueError):
    """The tool inputs were invalid. The values are never echoed."""


# -- shape extraction ----------------------------------------------------


def _shape_hint(entry: Any) -> dict[str, Any] | None:
    """One hint as shape: the kind and the missing type, join rule and
    producing server — never the hint text, keys or join values."""
    if not isinstance(entry, dict):
        return None
    if "past_route" in entry or "suggestion" in entry:
        return None  # a suggestion from this module, not a hint met
    if "candidates" in entry:
        out = {"kind": "missing_start"}
    elif "from" in entry:
        out = {"kind": "dangling"}
    else:
        return None
    for name in ("type", "rule", "produced_by"):
        value = entry.get(name)
        if isinstance(value, str):
            out[name] = value
    return out


def route_shape(record: Any) -> dict[str, Any] | None:
    """The route shape of one saved ``answer_path`` record, or ``None``.

    Only found and partial answers teach a route. The result passes through
    ``parse_shape``, so the written shape and a shape read back from disk are
    the same canonical record."""
    if not isinstance(record, dict) or record.get("record") != "answer_path":
        return None
    if not (record.get("found") is True or record.get("partial") is True):
        return None
    nodes = record.get("nodes")
    hops = record.get("hops")
    if not isinstance(nodes, list) or not nodes or not isinstance(hops, list):
        return None
    types = []
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("type"), str):
            return None
        types.append(node["type"])
    start: dict[str, Any] = {"type": types[0]}
    # The alert or rule name is part of the shape (Decision 25); the rest of
    # an Alert key (namespace, pod) is record data and is never kept.
    key = nodes[0].get("key")
    if types[0] == "Alert" and isinstance(key, str) and key:
        name = key.split("/", 1)[0]
        if name:
            start["name"] = name
    steps = []
    for hop in hops:
        if not isinstance(hop, dict) or not isinstance(hop.get("edge_type"), str):
            return None
        rule = hop.get("join_key")
        produced_by = []
        for call in hop.get("calls") or []:
            if (
                isinstance(call, dict)
                and isinstance(call.get("server"), str)
                and isinstance(call.get("tool"), str)
            ):
                pair = [call["server"], call["tool"]]
                if pair not in produced_by:
                    produced_by.append(pair)
        steps.append(
            {
                "edge_type": hop["edge_type"],
                "join_rule": rule if isinstance(rule, str) else None,
                "produced_by": produced_by,
            }
        )
    hints = []
    for entry in record.get("hints") or []:
        shape = _shape_hint(entry)
        if shape is not None and shape not in hints:
            hints.append(shape)
    missing = record.get("missing")
    if isinstance(missing, dict) and "candidates" not in missing:
        entry = {"kind": "missing"}
        for name in ("type", "rule", "produced_by"):
            value = missing.get(name)
            if isinstance(value, str):
                entry[name] = value
        # The named missing record is the most valuable hint: keep it first.
        if entry not in hints:
            hints.insert(0, entry)
    # Ancillary hints beyond the retention cap are summarised away, never
    # the route itself: a replica fleet must still teach its shape.
    hints = hints[:MAX_HINTS]
    candidate = {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "record": "route_shape",
        "outcome": "found" if record.get("found") is True else "partial",
        "start": start,
        "types": types,
        "steps": steps,
        "hints": hints,
    }
    answered_at = record.get("answered_at")
    if isinstance(answered_at, str):
        candidate["recorded_at"] = answered_at
    return parse_shape(candidate)


# -- shape validation (lines on disk are untrusted) ----------------------


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= MAX_TEXT else None


def parse_shape(obj: Any) -> dict[str, Any] | None:
    """Validate one shape record and rebuild it from a whitelist, dropping
    every unknown field. ``None`` when the record is corrupt or unsupported."""
    if not isinstance(obj, dict):
        return None
    if (
        obj.get("schema_version") != ROUTE_SCHEMA_VERSION
        or obj.get("record") != "route_shape"
    ):
        return None
    outcome = obj.get("outcome")
    if outcome not in ("found", "partial"):
        return None
    start_raw = obj.get("start")
    if not isinstance(start_raw, dict):
        return None
    start_type = _text(start_raw.get("type"))
    if start_type is None or not _NAME.fullmatch(start_type):
        return None
    name = start_raw.get("name")
    # A rule name is meaningful only for an Alert start (Decision 25).
    if name is not None and (_text(name) is None or start_type != "Alert"):
        return None
    types_raw = obj.get("types")
    if (
        not isinstance(types_raw, list)
        or not 1 <= len(types_raw) <= MAX_TYPES
        or not all(isinstance(t, str) and _NAME.fullmatch(t) for t in types_raw)
    ):
        return None
    steps_raw = obj.get("steps")
    # Internally consistent or corrupt: one step per hop of the type
    # sequence, and the sequence starts at the declared start type.
    if not isinstance(steps_raw, list) or len(steps_raw) != len(types_raw) - 1:
        return None
    if types_raw[0] != start_type:
        return None
    steps = []
    for raw in steps_raw:
        if not isinstance(raw, dict):
            return None
        edge_type = _text(raw.get("edge_type"))
        if edge_type is None or not _NAME.fullmatch(edge_type):
            return None
        rule = raw.get("join_rule")
        if rule is not None and _text(rule) is None:
            return None
        produced_raw = raw.get("produced_by")
        if not isinstance(produced_raw, list) or len(produced_raw) > MAX_PRODUCERS:
            return None
        produced_by = []
        for pair in produced_raw:
            if not (
                isinstance(pair, list)
                and len(pair) == 2
                and all(_text(part) is not None for part in pair)
            ):
                return None
            produced_by.append([pair[0], pair[1]])
        steps.append(
            {"edge_type": edge_type, "join_rule": rule, "produced_by": produced_by}
        )
    hints_raw = obj.get("hints")
    if hints_raw is None:
        hints_raw = []
    if not isinstance(hints_raw, list) or len(hints_raw) > MAX_HINTS:
        return None
    hints = []
    for raw in hints_raw:
        if not isinstance(raw, dict):
            return None
        kind = _text(raw.get("kind"))
        if kind is None:
            return None
        entry: dict[str, Any] = {"kind": kind}
        for name_ in ("type", "rule", "produced_by"):
            value = raw.get(name_)
            if value is not None:
                if _text(value) is None:
                    return None
                entry[name_] = value
        hints.append(entry)
    recorded_at = obj.get("recorded_at")
    if recorded_at is not None and _text(recorded_at) is None:
        return None
    start = {"type": start_type}
    if name is not None:
        start["name"] = name
    out: dict[str, Any] = {
        "schema_version": ROUTE_SCHEMA_VERSION,
        "record": "route_shape",
        "outcome": outcome,
        "start": start,
        "types": list(types_raw),
        "steps": steps,
        "hints": hints,
    }
    if recorded_at is not None:
        out["recorded_at"] = recorded_at
    return out


def group_key(shape: dict[str, Any]) -> str:
    """The identity of a route: start, type sequence and steps. The outcome
    and hints vary between runs of the same route and are aggregated."""
    return json.dumps(
        {
            "start": shape["start"],
            "types": shape["types"],
            "steps": shape["steps"],
        },
        sort_keys=True,
    )


# -- per-run reader ------------------------------------------------------


def _read(directory: Path, name: str, limit: int) -> bytes:
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
        )
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("not a regular file")
            if info.st_size > limit:
                raise ValueError("size limit")
            data = handle.read(limit + 1)
            if len(data) > limit:
                raise ValueError("size limit")
            return data
    finally:
        os.close(directory_fd)


def read_run_routes(directory: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """The route shapes of one run directory; corrupt lines are skipped
    with a note, never trusted."""
    try:
        data = _read(directory, ROUTES_FILE, MAX_FILE_BYTES)
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError):
        return [], [f"{ROUTES_FILE}: unreadable or size limit; skipped"]
    shapes = []
    skipped = 0
    chunks = data.splitlines()
    for chunk in chunks[:MAX_ROUTES]:
        try:
            # Per line: one undecodable line costs one record, not the run.
            shape = parse_shape(json.loads(chunk))
        except (ValueError, RecursionError):
            shape = None
        if shape is None:
            skipped += 1
        else:
            shapes.append(shape)
    skipped += max(0, len(chunks) - MAX_ROUTES)
    notes = []
    if skipped:
        notes.append(
            f"{ROUTES_FILE}: {skipped} corrupt or unsupported record(s); skipped"
        )
    return shapes, notes


# -- startup index -------------------------------------------------------


def run_directories(
    root: Path, *, max_runs: int | None = MAX_RUNS, max_scan: int | None = MAX_SCAN,
) -> tuple[list[Path], list[str]]:
    """Run directories, newest first; limits are optional for offline audits."""
    candidates = []
    notes = []
    try:
        with os.scandir(root) as entries:
            for position, entry in enumerate(entries):
                if max_scan is not None and position >= max_scan:
                    notes.append("Run scan limit reached; remaining entries skipped")
                    break
                if RUN_ID.fullmatch(entry.name) and entry.is_dir(
                    follow_symlinks=False
                ):
                    candidates.append(
                        (entry.stat(follow_symlinks=False).st_mtime, Path(entry.path))
                    )
    except FileNotFoundError:
        return [], notes
    candidates.sort(reverse=True)
    if max_runs is not None and len(candidates) > max_runs:
        notes.append("Run limit reached; older runs skipped")
    return [directory for _, directory in candidates[:max_runs]], notes


@dataclass
class RouteGroup:
    """One route shape aggregated over runs: counts and the last-seen date."""

    start: dict[str, Any]
    types: tuple[str, ...]
    steps: tuple[dict[str, Any], ...]
    key: str
    count: int = 0
    found: int = 0
    partial: int = 0
    last_seen: str | None = None
    hints: list[dict[str, Any]] = field(default_factory=list)

    def as_route(self) -> dict[str, Any]:
        return {
            "start": self.start,
            "types": list(self.types),
            "steps": [dict(step) for step in self.steps],
            "seen": self.count,
            "found": self.found,
            "partial": self.partial,
            "last_seen": self.last_seen,
            "hints": [dict(hint) for hint in self.hints],
        }


class RoutesIndex:
    """Every run's route shapes, aggregated. Built once at startup; the
    current run's own answers are not in it ("seen before" means before)."""

    def __init__(self) -> None:
        self.groups: dict[str, RouteGroup] = {}
        self.notes: list[str] = []

    @classmethod
    def load(cls, root: str | Path) -> "RoutesIndex":
        index = cls()
        candidates, scan_notes = run_directories(Path(root))
        index.notes.extend(scan_notes)
        for directory in candidates:
            try:
                shapes, notes = read_run_routes(directory)
            except OSError:
                index.notes.append(f"{directory.name}: unavailable; skipped")
                continue
            for shape in shapes:
                index.add(shape)
            index.notes.extend(f"{directory.name}: {note}" for note in notes)
        return index

    def add(self, shape: dict[str, Any]) -> None:
        key = group_key(shape)
        group = self.groups.get(key)
        if group is None:
            group = RouteGroup(
                start=dict(shape["start"]),
                types=tuple(shape["types"]),
                steps=tuple(dict(step) for step in shape["steps"]),
                key=key,
            )
            self.groups[key] = group
        group.count += 1
        if shape["outcome"] == "found":
            group.found += 1
        else:
            group.partial += 1
        recorded_at = shape.get("recorded_at")
        if isinstance(recorded_at, str) and (
            group.last_seen is None or recorded_at > group.last_seen
        ):
            group.last_seen = recorded_at
        for hint in shape.get("hints") or []:
            if len(group.hints) >= MAX_HINTS:
                break
            if hint not in group.hints:
                group.hints.append(dict(hint))

    def match(self, start_type: str, alert_name: str | None = None) -> list[RouteGroup]:
        """The groups for one start, most seen first, then most recent."""
        groups = [
            group
            for group in self.groups.values()
            if group.start["type"] == start_type
            and (alert_name is None or group.start.get("name") == alert_name)
        ]
        return sorted(
            groups, key=lambda g: (g.count, g.last_seen or "", g.key), reverse=True
        )

    def top(self, start_type: str, alert_name: str | None = None) -> RouteGroup | None:
        groups = self.match(start_type, alert_name)
        return groups[0] if groups else None

    def count(self, shape: dict[str, Any]) -> int:
        """How many past runs hold exactly this route shape."""
        group = self.groups.get(group_key(shape))
        return group.count if group is not None else 0


# -- the past_routes tool ------------------------------------------------


class PastRoutesTool:
    """The local, read-only ``past_routes`` tool: route shapes seen before."""

    def __init__(self, index: RoutesIndex) -> None:
        self.index = index

    def __call__(
        self, start_type: str, alert_name: str | None = None
    ) -> dict[str, Any]:
        if not isinstance(start_type, str) or not _NAME.fullmatch(start_type):
            raise PastRoutesError("start_type must be a node type name")
        if alert_name is not None and _text(alert_name) is None:
            raise PastRoutesError("alert_name must be a non-empty string")
        groups = self.index.match(start_type, alert_name)
        start: dict[str, Any] = {"type": start_type}
        if alert_name is not None:
            start["name"] = alert_name
        return {
            "start": start,
            "routes": [group.as_route() for group in groups[:TOP_ROUTES]],
            "other_routes_seen": [
                {"types": list(group.types), "seen": group.count}
                for group in groups[TOP_ROUTES : TOP_ROUTES + OTHER_ROUTES]
            ],
            "other_route_count": max(0, len(groups) - TOP_ROUTES),
            "reminder": REMINDER,
        }


def register_past_routes(proxy: Any, tool: PastRoutesTool) -> Any:
    """Register ``past_routes`` as a local tool (no upstream prefix, so the
    recorder treats it as local)."""

    @proxy.tool(
        name="past_routes",
        description=(
            "Read-only route shapes saved from earlier runs, shape only "
            "(start type and alert name, type sequence, edge types and join "
            "rules, producing tools, hints met): never keys, pod names or "
            "SHAs. Input: start_type and optional alert_name. Returns the "
            "top routes seen with counts and last-seen dates, plus other "
            "routes seen so you do not anchor on one. A past route is a "
            "suggestion, never a cause: re-read the current state before "
            "answering."
        ),
    )
    async def past_routes(
        start_type: str, alert_name: str | None = None
    ) -> dict[str, Any]:
        return tool(start_type=start_type, alert_name=alert_name)

    return past_routes
