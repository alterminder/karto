"""Named, read-only queries over recorded ledger metadata, not live state."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from .incidents import _records, _valid_answer
from .redact import REDACTED, redact_text
from .routes import run_directories

QUERIES = {
    "recurring-gaps": "Partial path shapes and missing record types, counted across runs",
    "empty-upstreams": "Empty mapped results by server/tool; old runs say not recorded",
    "partial-paths": "Each partial answer with its run and missing hop",
    "unused-rules": "Join rules with no matches in any recorded run",
    "refusals": "Refused write tool calls by server/tool",
    "credentials": "Per-call credential fingerprints at the proxy's upstream boundary; old calls say not recorded",
}
COLUMNS = {
    "list": ("name", "description"),
    "recurring-gaps": ("path", "end_type", "missing_type", "rule", "run_count", "answer_count"),
    "empty-upstreams": ("server", "tool", "count", "run_count"),
    "partial-paths": ("run_id", "answer", "path", "end_type", "missing"),
    "unused-rules": ("rule", "run_count", "dangling"),
    "refusals": ("server", "tool", "count", "run_count"),
    "credentials": ("run_id", "call_id", "upstream", "server", "tool", "kind", "fingerprint"),
}


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# The exact kind shapes config._fingerprint_headers writes: "none", "bearer",
# or the lowercased credential header name, which redact() may rewrite with
# the redaction marker. Anything else is corrupt and never printed.
_KIND_NAME_RE = re.compile(r"[a-z0-9!#$%&'*+.^_`|~-]+")
_NONE_CREDENTIAL = {"kind": "none", "fingerprint": "none"}


def _valid_kind(kind: str) -> bool:
    normalized = kind.replace(REDACTED, "-")
    return (
        len(kind) <= 128
        and redact_text(kind) == kind
        and _KIND_NAME_RE.fullmatch(normalized) is not None
    )


def _valid_credential(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    kind, fingerprint = entry.get("kind"), entry.get("fingerprint")
    if not isinstance(kind, str) or not isinstance(fingerprint, str) or not _valid_kind(kind):
        return False
    if kind == "none":
        return fingerprint == "none"
    return re.fullmatch(r"[0-9a-f]{12}", fingerprint) is not None


def _partial(record: dict) -> dict:
    missing = record.get("missing")
    end = record.get("end")
    if (
        not _valid_answer(record) or not record["nodes"]
        or not isinstance(end, dict) or not isinstance(end.get("type"), str)
        or not isinstance(missing, dict) or not isinstance(missing.get("type"), str)
    ):
        raise ValueError("corrupt partial answer")
    clean = {"type": missing["type"]}
    for field in ("rule", "produced_by", "hint", "record", "value"):
        value = missing.get(field)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError("corrupt missing hop")
            clean[field] = value
    if "from" in missing:
        ref = missing["from"]
        if not isinstance(ref, dict) or not all(isinstance(ref.get(k), str) for k in ("type", "key")):
            raise ValueError("corrupt missing hop")
        clean["from"] = {k: ref[k] for k in ("type", "key")}
    return {
        "path": [node["type"] for node in record["nodes"]],
        "end_type": end["type"], "missing": clean,
    }


def query_audit(root: str | Path, name: str) -> dict[str, Any]:
    if name not in QUERIES:
        raise ValueError("unknown audit query")
    directories, notes = run_directories(Path(root), max_runs=None, max_scan=None)
    counts: Counter = Counter()
    runs: dict[Any, set[str]] = defaultdict(set)
    matched = set()
    rows = []
    filename = {
        "recurring-gaps": "answers.jsonl", "partial-paths": "answers.jsonl",
        "empty-upstreams": "checked.json", "unused-rules": "join_stats.jsonl",
        "refusals": "policy.jsonl", "credentials": "calls.jsonl",
    }[name]
    for directory in sorted(directories):
        run_id = directory.name
        read_notes: list[str] = []
        records = _records(
            directory, filename, read_notes, lines=filename.endswith(".jsonl"),
            max_records=None,
        )
        # Answers and policy files only exist after the first answer/refusal.
        if filename in ("answers.jsonl", "policy.jsonl"):
            read_notes = [n for n in read_notes if n != f"{filename}: missing; skipped"]
        notes.extend(f"{run_id}: {note}" for note in read_notes)
        if name == "empty-upstreams" and not records:
            notes.append(f"{run_id}: empty-upstreams: not recorded")
        for index, record in enumerate(records, 1):
            try:
                if name in ("recurring-gaps", "partial-paths"):
                    if record.get("record") != "answer_path" or record.get("partial") is not True:
                        continue
                    partial = _partial(record)
                    if name == "partial-paths":
                        rows.append({"run_id": run_id, "answer": index, **partial})
                        continue
                    key = (
                        tuple(partial["path"]), partial["end_type"],
                        partial["missing"]["type"], partial["missing"].get("rule", ""),
                    )
                    counts[key] += 1
                    runs[key].add(run_id)
                elif name == "credentials":
                    if record.get("record") != "tool_call":
                        continue
                    fields = {key: record.get(key) for key in ("call_id", "upstream", "server", "tool")}
                    if not all(isinstance(fields[k], str) for k in ("call_id", "server", "tool")):
                        raise ValueError("corrupt credential call")
                    # Only an absent field is legacy evidence; an explicit
                    # null or a "none" entry mixed with real credentials is
                    # corrupt, as is any kind outside the producer's shapes.
                    if "credentials" not in record:
                        if fields["upstream"] is not None and not isinstance(fields["upstream"], str):
                            raise ValueError("corrupt credential call")
                        credentials = [{"kind": "not recorded", "fingerprint": None}]
                    else:
                        credentials = record["credentials"]
                        if (
                            not isinstance(fields["upstream"], str)
                            or not isinstance(credentials, list) or not credentials
                            or not all(_valid_credential(c) for c in credentials)
                            or (any(c["kind"] == "none" for c in credentials)
                                and credentials != [_NONE_CREDENTIAL])
                        ):
                            raise ValueError("corrupt credential fingerprint")
                    rows.extend({"run_id": run_id, **fields, "kind": c["kind"], "fingerprint": c["fingerprint"]} for c in credentials)
                elif name == "unused-rules":
                    if record.get("record") != "join_stats":
                        continue
                    key = record.get("rule")
                    if not isinstance(key, str) or not _count(record.get("matched")) or not _count(record.get("dangling")):
                        raise ValueError("corrupt join counts")
                    if record["matched"] > 0:
                        matched.add(key)
                    counts[key] += record["dangling"]
                    runs[key].add(run_id)
                elif name == "refusals":
                    if record.get("record") != "write_refused" or record.get("kind", "tool") != "tool":
                        continue
                    server, tool = record.get("server"), record.get("tool")
                    if not all(value is None or isinstance(value, str) for value in (server, tool)):
                        raise ValueError("corrupt refusal")
                    key = (server or "unknown", tool or "unknown")
                    counts[key] += 1
                    runs[key].add(run_id)
                else:
                    if record.get("record") != "checked" or "empty_tool_calls" not in record:
                        notes.append(f"{run_id}: empty-upstreams: not recorded")
                        continue
                    calls = record["empty_tool_calls"]
                    if not isinstance(calls, list) or not all(
                        isinstance(call, dict)
                        and isinstance(call.get("server"), str)
                        and isinstance(call.get("tool"), str)
                        and _count(call.get("count"))
                        for call in calls
                    ):
                        raise ValueError("corrupt empty-result counts")
                    for call in calls:
                        if call["count"]:
                            key = (call["server"], call["tool"])
                            counts[key] += call["count"]
                            runs[key].add(run_id)
            except ValueError as error:
                notes.append(f"{run_id}: {filename}: {error}; skipped")
    if name == "recurring-gaps":
        rows = [
            {"path": list(path), "end_type": end, "missing_type": missing, "rule": rule or None,
             "run_count": len(runs[key]), "answer_count": counts[key]}
            for key in sorted(counts)
            for path, end, missing, rule in [key]
        ]
    elif name == "unused-rules":
        rows = [
            {"rule": key, "run_count": len(runs[key]), "dangling": counts[key]}
            for key in sorted(counts) if key not in matched
        ]
    elif name in ("empty-upstreams", "refusals"):
        rows = [
            {"server": key[0], "tool": key[1], "count": counts[key], "run_count": len(runs[key])}
            for key in sorted(counts)
        ]
    return {"query": name, "runs_scanned": len(directories), "rows": rows, "notes": list(dict.fromkeys(notes))}


def print_audit(root: str | Path, name: str, *, as_json: bool = False) -> int:
    result = (
        {"query": "list", "rows": [{"name": k, "description": v} for k, v in QUERIES.items()], "notes": []}
        if name == "list" else query_audit(root, name)
    )
    if as_json:
        print(json.dumps(result, sort_keys=True))
        return 0
    columns = COLUMNS[name]
    table = [[column.upper() for column in columns]]
    for row in result["rows"]:
        cells = []
        for column in columns:
            value = row.get(column)
            text = json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value) if value is not None else "-"
            cells.append(text.encode("unicode_escape").decode("ascii"))
        table.append(cells)
    widths = [max(len(row[index]) for row in table) for index in range(len(columns))]
    for row in table:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())
    if not result["rows"]:
        print("No matching records.")
    for note in result["notes"]:
        print(note, file=sys.stderr)
    return 0
