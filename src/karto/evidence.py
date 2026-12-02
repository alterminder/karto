"""The local, read-only ``evidence_query`` tool: past runs' verified paths.

A derived index, rebuilt when the evidence changes and cached across
runtimes, kept under the data dir: for every run directory under the evidence
root (a validated 32-hex run id), one entry per saved answer whose closed
``path_NNNN.rl`` export verifies against the SHA-256 recorded in the run's
``answers.jsonl``. The bytes are read once through a single fd (no symlink is
followed) and the digest is checked over exactly those bytes; the store is
then opened from a private temporary copy of them, never by re-opening the
original path, so a swapped or tampered file can never be read back. Nothing
from a missing, oversized or digest-mismatched file is indexed (never from
unverified files), and a record whose node identities are not all inside the
verified export is dropped as tampered. Lines on disk are untrusted: the
reader re-validates every field and rebuilds each entry from a whitelist.
Queries return which past runs linked a record and the paths (type sequences
and keys) with their dates, labelled a dated observation, never current
state. A free-text query (``text``) ranks the same verified runs by BM25
score through Relate's built-in full-text index (no embedding model) over
the text saved per verified run: node keys from the digest-verified path
export, ``answers.jsonl`` summaries and hints (ledger prose outside the
``.rl`` digest, re-redacted on read), and manifest-verified handoff
``brief.md`` proposals whose path copy matches an accepted run export —
never raw tool results.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import relate

from .graph_tools import parse_node_ref
from .ledger import SCHEMA_VERSION, SUPPORTED_SCHEMA_VERSIONS
from .mapper import _REPO_KEY_SEPARATORS
from .redact import redact_text
from .routes import (
    MAX_FILE_BYTES,
    _read,
    run_directories,
)

ANSWERS_FILE = "answers.jsonl"
INDEX_FILE = "evidence_index.jsonl"

MAX_ANSWERS = 200
MAX_TYPES = 20
MAX_KEY = 512
MAX_TEXT = 200
MAX_PATH_FILE_BYTES = 8 * 1024 * 1024

MAX_RESULT_RUNS = 20
MAX_RESULT_PATHS = 50
MAX_DOC_CHARS = 4000
MAX_SNIPPET = 600
MAX_BRIEFS = 20
BRIEF_PROPOSAL_HEADING = "## Proposed change and verification"

_PATH_FILE = re.compile(r"path_[0-9]+\.rl\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")

NOTE = "dated observation, not current state"

EVIDENCE_ARGS_ERROR = (
    "evidence_query takes record ('Type:key' or {type, key}), or type (a "
    "node type name) with filter (a string, matched against the record key "
    "and its '/'-separated prefixes), or text (free-text description of an "
    "incident, searched over past runs' saved summaries, hints and fix "
    "briefs)"
)


class EvidenceError(ValueError):
    """The tool inputs were invalid. The values are never echoed."""


@dataclass(frozen=True)
class EvidencePath:
    """One verified saved path: where it came from and what it linked."""

    run_id: str
    linked_at: str | None
    outcome: str
    types: tuple[str, ...]
    keys: tuple[str, ...]
    # The saved prose (summary and hints) from answers.jsonl for this
    # verified path: ledger prose is not covered by the .rl SHA-256, so it is
    # re-redacted on read and never written back to the schema-versioned line.
    text: str = ""

    def matches(self, label: str, value: str, exact: bool) -> bool:
        separator = _REPO_KEY_SEPARATORS.get(label)
        for node_type, key in zip(self.types, self.keys):
            if node_type != label:
                continue
            if exact and key == value:
                return True
            if not exact and (
                key == value
                or key.startswith(value + "/")
                or (separator is not None and key.rsplit(separator, 1)[-1] == value)
            ):
                return True
        return False

    def as_path(self) -> dict[str, Any]:
        return {
            "types": list(self.types),
            "keys": list(self.keys),
            "outcome": self.outcome,
            "linked_at": self.linked_at,
        }

    def as_record(self) -> dict[str, Any]:
        """The derived-index line (schema-versioned, rebuildable)."""
        return {
            "schema_version": SCHEMA_VERSION,
            "record": "evidence_path",
            "run_id": self.run_id,
            **self.as_path(),
        }


def read_run_timing(directory: Path, notes: list[str] | None = None) -> dict[str, Any] | None:
    notes = notes if notes is not None else []
    try:
        data = _read(directory, "calls.jsonl", 8 * 1024 * 1024)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        notes.append("calls.jsonl: unreadable or size limit; timing unavailable")
        return None
    calls = {}
    pending = set()
    incomplete = False
    lines = data.splitlines()
    for line in lines[:20000]:
        try:
            call = json.loads(line)
            if not isinstance(call, dict) or call.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS:
                raise ValueError
            call_id = call.get("call_id")
            if not isinstance(call_id, str) or not 0 < len(call_id) <= MAX_KEY:
                raise ValueError
            if call.get("session_id") != directory.name:
                raise ValueError
            if call.get("record") == "call_pending":
                pending.add(call_id)
                continue
            if call.get("record") != "tool_call":
                raise ValueError
            for key in ("server", "tool", "started_at", "ended_at"):
                if not isinstance(call.get(key), str) or not 0 < len(call[key]) <= MAX_KEY:
                    raise ValueError
            for key in ("start_offset_ms", "duration_ms", "upstream_ms", "proxy_ms"):
                value = call.get(key)
                if type(value) not in (int, float) or not 0 <= value <= 1e12:
                    raise ValueError
            if not math.isclose(call["duration_ms"], call["upstream_ms"] + call["proxy_ms"], abs_tol=0.001):
                raise ValueError
            size = call.get("response_bytes")
            if size is not None and (type(size) is not int or not 0 <= size <= 1e12):
                raise ValueError
            if call_id in calls:
                raise ValueError
            call["response_bytes"] = size
            calls[call_id] = call
        except (ValueError, RecursionError):
            incomplete = True
    incomplete |= len(lines) > 20000 or bool(pending - calls.keys())
    if incomplete:
        notes.append("calls.jsonl: incomplete or corrupt timing records; totals are partial")
    if not calls:
        return None
    ordered = sorted(calls.values(), key=lambda c: c["start_offset_ms"])
    first = ordered[0]["start_offset_ms"]
    end = first
    agent_ms = upstream_ms = proxy_ms = 0.0
    tools: dict[tuple[str, str], dict[str, Any]] = {}
    unknown_sizes = 0
    for call in ordered:
        start = call["start_offset_ms"]
        agent_ms += max(0, start - end)
        end = max(end, start + call["duration_ms"])
        upstream_ms += call["upstream_ms"]
        proxy_ms += call["proxy_ms"]
        pair = (call["server"], call["tool"])
        tool = tools.setdefault(pair, {"server": pair[0], "tool": pair[1], "call_count": 0, "response_bytes": 0})
        tool["call_count"] += 1
        tool["response_bytes"] += call["response_bytes"] or 0
        unknown_sizes += call["response_bytes"] is None
    for tool in tools.values():
        tool["response_tokens_estimate"] = tool["response_bytes"] / 4
    total_bytes = sum(t["response_bytes"] for t in tools.values())
    return {
        "call_count": len(ordered),
        "wall_ms": end - first,
        "upstream_ms": upstream_ms,
        "proxy_ms": proxy_ms,
        "agent_ms": agent_ms,
        "overlap_ms": max(0, upstream_ms + proxy_ms + agent_ms - (end - first)),
        "response_bytes": total_bytes,
        "response_tokens_estimate": total_bytes / 4,
        "unknown_response_sizes": unknown_sizes,
        "partial": incomplete,
        "top_tools": sorted(tools.values(), key=lambda t: (-t["response_bytes"], t["server"], t["tool"]))[:5],
    }


# -- answer validation (lines on disk are untrusted) ----------------------


def parse_answer(obj: Any) -> dict[str, Any] | None:
    """Validate one saved ``answer_path`` line that claims a path export and
    rebuild it from a whitelist. ``None`` when it is corrupt or unsupported."""
    if not isinstance(obj, dict):
        return None
    if (
        obj.get("record") != "answer_path"
        # Version 1 records (short node keys) stay readable as written.
        or obj.get("schema_version") not in SUPPORTED_SCHEMA_VERSIONS
    ):
        return None
    if not (obj.get("found") is True or obj.get("partial") is True):
        return None
    name = obj.get("path_subgraph_file")
    digest = obj.get("path_subgraph_sha256")
    if not isinstance(name, str) or not _PATH_FILE.fullmatch(name):
        return None
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        return None
    nodes = obj.get("nodes")
    if not isinstance(nodes, list) or not 1 <= len(nodes) <= MAX_TYPES:
        return None
    types: list[str] = []
    keys: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            return None
        node_type = node.get("type")
        key = node.get("key")
        if not isinstance(node_type, str) or not _NAME.fullmatch(node_type):
            return None
        if not isinstance(key, str) or not 0 < len(key) <= MAX_KEY:
            return None
        types.append(node_type)
        keys.append(key)
    linked_at = obj.get("answered_at")
    if not isinstance(linked_at, str) or not 0 < len(linked_at) <= MAX_TEXT:
        linked_at = None
    summary = obj.get("summary")
    parts = [summary] if isinstance(summary, str) and summary else []
    hints = obj.get("hints")
    if isinstance(hints, list):
        for hint in hints:
            if isinstance(hint, dict) and isinstance(hint.get("hint"), str):
                parts.append(hint["hint"])
    # The path SHA-256 covers the .rl export, not answers.jsonl prose; scrub
    # untrusted on-disk summary/hint strings before they enter the index.
    return {
        "file": name,
        "sha256": digest,
        "linked_at": linked_at,
        "outcome": "found" if obj.get("found") is True else "partial",
        "types": types,
        "keys": keys,
        "text": redact_text(" ".join(parts))[:MAX_DOC_CHARS],
    }


# -- digest verification ---------------------------------------------------


def read_regular(path: Path, limit: int) -> bytes | None:
    """The file's bytes, read once through a single fd opened without
    following a symlink. ``None`` when it is missing, not a regular file or
    over ``limit`` (never trusted)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def export_nodes(data: bytes) -> set[tuple[str, str]] | None:
    """The record identities inside the verified bytes. The bytes are copied
    to a private temporary file and that copy is opened read-only: the digest
    was checked over exactly these bytes, so the original path is never
    re-opened and a swapped file can never be read back."""
    try:
        with tempfile.TemporaryDirectory(prefix="karto-evidence-") as staging:
            target = Path(staging) / "path.rl"
            target.write_bytes(data)
            db = relate.connect(str(target), read_only=True)
            try:
                rows = db.execute(
                    "MATCH (n) WHERE NOT n:ToolCall AND NOT n:LedgerMeta "
                    "RETURN labels(n)[0] AS label, n.key AS key"
                ).fetchall()
                return {(row["label"], row["key"]) for row in rows}
            finally:
                db.close()
    except Exception:
        return None


# -- per-run reader -------------------------------------------------------


def read_run_evidence(
    directory: Path, run_id: str
) -> tuple[list[EvidencePath], list[str]]:
    """The verified answer paths of one run directory. A line that claims a
    path export but fails validation, digest verification or the identity
    cross-check is skipped with a note; a not-found answer teaches no path
    and is not evidence."""
    try:
        data = _read(directory, ANSWERS_FILE, MAX_FILE_BYTES)
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError):
        return [], [f"{ANSWERS_FILE}: unreadable or size limit; skipped"]
    entries: list[EvidencePath] = []
    skipped = 0
    chunks = data.splitlines()
    # The newest answers: a long run's latest paths are the ones to recall.
    for chunk in chunks[-MAX_ANSWERS:]:
        try:
            obj = json.loads(chunk)
        except (ValueError, RecursionError):
            skipped += 1
            continue
        if not isinstance(obj, dict) or not (
            obj.get("found") is True or obj.get("partial") is True
        ):
            continue
        answer = parse_answer(obj)
        if answer is None:
            skipped += 1
            continue
        export = directory / answer["file"]
        data = read_regular(export, MAX_PATH_FILE_BYTES)
        if data is None or hashlib.sha256(data).hexdigest() != answer["sha256"]:
            skipped += 1
            continue
        inside = export_nodes(data)
        if inside is None or not set(zip(answer["types"], answer["keys"])) <= inside:
            skipped += 1
            continue
        entries.append(
            EvidencePath(
                run_id=run_id,
                linked_at=answer["linked_at"],
                outcome=answer["outcome"],
                types=tuple(answer["types"]),
                keys=tuple(answer["keys"]),
                text=answer["text"],
            )
        )
    notes = []
    if skipped:
        notes.append(
            f"{ANSWERS_FILE}: {skipped} unverified or corrupt record(s); skipped"
        )
    if len(chunks) > MAX_ANSWERS:
        notes.append(
            f"{ANSWERS_FILE}: only the newest {MAX_ANSWERS} of {len(chunks)} records searched"
        )
    return entries, notes


def _bundle_signature_entries(
    handoff_fd: int, bundle_name: str
) -> list[tuple[str, int, int, int, int]]:
    """No-follow stats for one bundle directory, its ``manifest.json`` and
    every file listed in that manifest."""
    from .handoff_bundle import MAX_MANIFEST, _open_dir_at, _read_at

    if not _HEX32.fullmatch(bundle_name):
        return []
    prefix = f"handoff/{bundle_name}"
    out: list[tuple[str, int, int, int, int]] = []
    try:
        info = os.stat(bundle_name, dir_fd=handoff_fd, follow_symlinks=False)
    except (OSError, ValueError):
        return out
    out.append((prefix, info.st_mode, info.st_ino, info.st_mtime_ns, info.st_size))
    if not stat.S_ISDIR(info.st_mode):
        return out
    try:
        bundle_fd = _open_dir_at(handoff_fd, bundle_name)
    except OSError:
        return out
    try:
        try:
            m_info = os.stat("manifest.json", dir_fd=bundle_fd, follow_symlinks=False)
        except OSError:
            return out
        out.append(
            (
                f"{prefix}/manifest.json",
                m_info.st_mode,
                m_info.st_ino,
                m_info.st_mtime_ns,
                m_info.st_size,
            )
        )
        try:
            manifest = json.loads(_read_at(bundle_fd, "manifest.json", MAX_MANIFEST))
        except (OSError, ValueError, UnicodeDecodeError, RecursionError):
            return out
        files = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(files, list):
            return out
        for entry in files:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            if (
                not isinstance(name, str)
                or not name
                or "\x00" in name
                or Path(name).name != name
                or name in (".", "..", "manifest.json")
            ):
                continue
            try:
                f_info = os.stat(name, dir_fd=bundle_fd, follow_symlinks=False)
            except (OSError, ValueError):
                continue
            out.append(
                (
                    f"{prefix}/{name}",
                    f_info.st_mode,
                    f_info.st_ino,
                    f_info.st_mtime_ns,
                    f_info.st_size,
                )
            )
    finally:
        os.close(bundle_fd)
    return out


def _run_signature(directory: Path) -> tuple[tuple[str, int, int, int, int], ...]:
    """Change marker for one run: the no-follow stat of ``answers.jsonl``,
    every path file, and every handoff bundle's ``manifest.json`` and
    manifest-listed files, so a swapped or edited export or bundle file is
    re-verified instead of trusted from the cache. A symlink is its own entry
    (the reader follows none)."""
    from .handoff_bundle import _open_dir_at

    entries: list[tuple[str, int, int, int, int]] = []
    try:
        run_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return ()
    try:
        for name in os.listdir(run_fd):
            if name == "handoff":
                try:
                    h_info = os.stat("handoff", dir_fd=run_fd, follow_symlinks=False)
                except OSError:
                    continue
                entries.append(
                    ("handoff", h_info.st_mode, h_info.st_ino, h_info.st_mtime_ns, h_info.st_size)
                )
                if not stat.S_ISDIR(h_info.st_mode):
                    continue
                try:
                    handoff_fd = _open_dir_at(run_fd, "handoff")
                except OSError:
                    continue
                try:
                    for bundle_name in os.listdir(handoff_fd):
                        if not _HEX32.fullmatch(bundle_name):
                            continue
                        entries.extend(_bundle_signature_entries(handoff_fd, bundle_name))
                finally:
                    os.close(handoff_fd)
                continue
            if name != ANSWERS_FILE and not _PATH_FILE.fullmatch(name):
                continue
            try:
                info = os.stat(name, dir_fd=run_fd, follow_symlinks=False)
            except OSError:
                continue
            entries.append((name, info.st_mode, info.st_ino, info.st_mtime_ns, info.st_size))
    except OSError:
        pass
    finally:
        os.close(run_fd)
    return tuple(sorted(entries))


def _verified_exports(directory: Path) -> set[tuple[str, str]]:
    """The ``(path_file, sha256)`` pairs of exports accepted for this run:
    each record must pass schema validation, the no-follow file digest check
    and the node-identity cross-check inside the verified ``.rl`` bytes."""
    try:
        data = _read(directory, ANSWERS_FILE, MAX_FILE_BYTES)
    except (OSError, ValueError):
        return set()
    accepted: set[tuple[str, str]] = set()
    for chunk in data.splitlines()[:MAX_ANSWERS]:
        try:
            obj = json.loads(chunk)
        except (ValueError, RecursionError):
            continue
        if not isinstance(obj, dict) or not (
            obj.get("found") is True or obj.get("partial") is True
        ):
            continue
        answer = parse_answer(obj)
        if answer is None:
            continue
        export = read_regular(directory / answer["file"], MAX_PATH_FILE_BYTES)
        if export is None or hashlib.sha256(export).hexdigest() != answer["sha256"]:
            continue
        inside = export_nodes(export)
        if inside is None or not set(zip(answer["types"], answer["keys"])) <= inside:
            continue
        accepted.add((answer["file"], answer["sha256"]))
    return accepted


def read_run_briefs(directory: Path, run_id: str) -> list[tuple[str, str | None, str]]:
    """(scope id, created_at, brief text) for every handoff bundle whose
    manifest verifies and whose path copy matches the filename and SHA-256 of
    one of the run's accepted exports. ``_verify_bundle`` walks anchored
    ``O_NOFOLLOW`` directory fds (no ``resolve()``, so symlink components are
    refused), requires a manifest entry for ``brief.md``, and returns the
    exact ``brief.md`` and path bytes whose digests were verified."""
    from .handoff_bundle import _open_dir_at, _open_run_tree, _verify_bundle

    if ".." in directory.parts:
        return []
    abs_run = Path(os.path.abspath(directory))
    try:
        root_fd, run_fd = _open_run_tree(abs_run)
    except OSError:
        return []
    try:
        try:
            handoff_fd = _open_dir_at(run_fd, "handoff")
        except OSError:
            return []
        try:
            names = sorted(
                name for name in os.listdir(handoff_fd) if _HEX32.fullmatch(name)
            )[:MAX_BRIEFS]
        finally:
            os.close(handoff_fd)
    finally:
        os.close(run_fd)
        os.close(root_fd)
    if not names:
        return []
    verified_exports = _verified_exports(abs_run)
    if not verified_exports:
        return []
    handoff = abs_run / "handoff"
    briefs: list[tuple[str, str | None, str]] = []
    for name in names:
        bundle = handoff / name
        try:
            manifest, path_name, path_bytes, brief_bytes, _ = _verify_bundle(bundle)
        except ValueError:
            continue
        path_sha256 = hashlib.sha256(path_bytes).hexdigest()
        if (
            manifest.get("run_id") != run_id
            or manifest.get("scope_id") != name
            or (path_name, path_sha256) not in verified_exports
        ):
            continue
        created_at = manifest.get("created_at")
        if not isinstance(created_at, str) or not 0 < len(created_at) <= MAX_TEXT:
            created_at = None
        brief = brief_bytes.decode("utf-8", errors="replace")
        briefs.append((name, created_at, brief))
    return briefs


# -- derived index --------------------------------------------------------


class EvidenceIndex:
    """Every past run's verified answer paths, derived from the per-run
    records and cached across runtimes. The copy under the data dir is
    derived only: delete it and the next build rewrites it.

    The cache key is the evidence root and the build signature the set of
    run directories with the stat of their ``answers.jsonl`` and every path
    file: the index is rebuilt only when the evidence changes (a new run, new
    answers in a run, or a swapped export that must be re-verified), never on
    every session swap.
    """

    _cache: dict[Path, tuple[tuple, "EvidenceIndex"]] = {}

    def __init__(self) -> None:
        self.paths: list[EvidencePath] = []
        self.briefs: list[tuple[str, str, str | None, str]] = []
        self.notes: list[str] = []
        self._search: "FullTextSearch | None" = None
        self._search_failed = False

    @classmethod
    def load(cls, root: str | Path, data_dir: str | Path | None = None) -> "EvidenceIndex":
        root = Path(root)
        candidates, scan_notes = run_directories(root)
        signature = tuple(
            (directory.name, _run_signature(directory)) for directory in candidates
        )
        cached = cls._cache.get(root)
        if cached is not None and cached[0] == signature:
            index = cached[1]
        else:
            index = cls()
            index.notes.extend(scan_notes)
            for directory in candidates:
                try:
                    entries, notes = read_run_evidence(directory, directory.name)
                except OSError:
                    index.notes.append(f"{directory.name}: unavailable; skipped")
                    continue
                index.paths.extend(entries)
                index.notes.extend(f"{directory.name}: {note}" for note in notes)
                if entries:
                    try:
                        index.briefs.extend(
                            (directory.name, *brief)
                            for brief in read_run_briefs(directory, directory.name)
                        )
                    except OSError:
                        index.notes.append(f"{directory.name}: briefs unavailable; skipped")
            if index.paths or index.briefs:
                index._build_search()
            cls._cache[root] = (signature, index)
        if data_dir is not None:
            index._write(Path(data_dir) / INDEX_FILE)
        if (
            (index.paths or index.briefs)
            and index._search is None
            and not index._search_failed
        ):
            index._build_search()
        return index

    def _build_search(self) -> None:
        # Built once per evidence change, lazily in process: the corpus is
        # small (bounded runs x answers) and fully derived, so a persisted
        # copy would add a second cache to invalidate for no measurable gain.
        try:
            self._search = FullTextSearch(self.paths, self.briefs)
        except Exception:
            self._search = None
            self._search_failed = True
            self.notes.append("full-text index unavailable; text search returns no matches")

    def _write(self, target: Path) -> None:
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8") as handle:
                for entry in self.paths:
                    handle.write(json.dumps(entry.as_record(), sort_keys=True) + "\n")
        except OSError:
            self.notes.append(f"{INDEX_FILE}: not written; the in-memory index is used")


# -- full-text search (Relate's built-in BM25 index) -----------------------


def _snippet(text: str, terms: set[str]) -> str:
    """One bounded window of the indexed (redacted) text around the
    first query-term hit; the whole text when nothing hits or it is short."""
    if len(text) <= MAX_SNIPPET:
        return text
    lowered = text.lower()
    positions = [lowered.find(term) for term in terms if lowered.find(term) >= 0]
    start = max(0, min(positions) - MAX_SNIPPET // 3) if positions else 0
    return text[start : start + MAX_SNIPPET]


class FullTextSearch:
    """BM25 over the verified runs' saved text, in an in-memory Relate store
    rebuilt whenever the evidence index rebuilds, queried through Relate's
    full-text index (``CALL db.index.fulltext.queryNodes``; ``MATCH (n:Doc)
    SEARCH n IN (FULLTEXT INDEX …)`` uses the same BM25 index)."""

    def __init__(
        self,
        paths: list[EvidencePath],
        briefs: list[tuple[str, str, str | None, str]],
    ) -> None:
        self.docs: list[dict[str, Any]] = []
        for path in paths:
            keys = " ".join(path.keys)
            prose = redact_text(path.text) if path.text else ""
            text = " ".join(part for part in (prose, keys) if part)[:MAX_DOC_CHARS]
            self.docs.append(
                {
                    "run_id": path.run_id,
                    "saved_at": path.linked_at,
                    "kind": "answer_path",
                    "text": text,
                    "path": path.as_path(),
                }
            )
        for run_id, scope_id, created_at, brief in briefs:
            # The proposal is the incident-specific part; the boilerplate
            # header and linked-path list repeat in every brief and would
            # score every query the same.
            _, _, proposal = brief.partition(BRIEF_PROPOSAL_HEADING)
            raw = proposal.strip() or brief
            text = redact_text(raw, allowed_ids=(run_id, scope_id))[:MAX_DOC_CHARS]
            self.docs.append(
                {
                    "run_id": run_id,
                    "saved_at": created_at,
                    "kind": "fix_brief",
                    "scope_id": scope_id,
                    "text": text,
                }
            )
        self.db = relate.connect(":memory:")
        try:
            self.db.execute(
                "CREATE FULLTEXT INDEX evidence_text IF NOT EXISTS "
                "FOR (n:Doc) ON EACH [n.text]"
            )
            for doc_id, doc in enumerate(self.docs):
                self.db.execute(
                    "CREATE (n:Doc {doc_id: $doc_id, text: $text})",
                    {"doc_id": doc_id, "text": doc["text"]},
                )
        except Exception:
            self.db.close()
            raise

    def query(self, text: str) -> list[tuple[dict[str, Any], float]]:
        # Plain words OR-ed: a description shares some words with a past
        # incident, not all of them; Lucene operators in the input stay data.
        terms = re.findall(r"[A-Za-z0-9_]+", text.lower())[:32]
        if not terms:
            return []
        query = " OR ".join(dict.fromkeys(terms))
        try:
            rows = self.db.execute(
                "CALL db.index.fulltext.queryNodes('evidence_text', $query) "
                "YIELD node, score RETURN node.doc_id AS doc_id, score LIMIT $limit",
                {"query": query, "limit": MAX_RESULT_PATHS * 4},
            ).fetchall()
        except Exception:
            return []  # a query the index cannot parse teaches no match
        lowered = set(terms)
        results = []
        for row in rows:
            doc = dict(self.docs[row["doc_id"]])
            doc["snippet"] = _snippet(doc.pop("text"), lowered)
            results.append((doc, row["score"]))
        return results


# -- the evidence_query tool ----------------------------------------------


class EvidenceQueryTool:
    """The local, read-only ``evidence_query`` tool: which past runs linked a
    record, from digest-verified path exports only."""

    def __init__(self, index: EvidenceIndex) -> None:
        self.index = index

    def _text_query(self, text: str) -> dict[str, Any]:
        if not isinstance(text, str) or not 0 < len(text.strip()) <= MAX_TEXT:
            raise EvidenceError(EVIDENCE_ARGS_ERROR)
        ranked = self.index._search.query(text) if self.index._search else []
        runs: list[dict[str, Any]] = []
        by_run: dict[str, dict[str, Any]] = {}
        used = 0
        truncated = False
        for doc, score in ranked:
            if used >= MAX_RESULT_PATHS:
                truncated = True
                break
            entry = by_run.get(doc["run_id"])
            if entry is None:
                if len(runs) >= MAX_RESULT_RUNS:
                    truncated = True
                    break
                entry = {"run_id": doc["run_id"], "score": score, "matches": []}
                by_run[doc["run_id"]] = entry
                runs.append(entry)
            match = {
                "kind": doc["kind"],
                "saved_at": doc["saved_at"],
                "snippet": doc["snippet"],
                "score": score,
            }
            if "path" in doc:
                match["path"] = doc["path"]
            if "scope_id" in doc:
                match["scope_id"] = doc["scope_id"]
            entry["matches"].append(match)
            used += 1
        result: dict[str, Any] = {
            "query": {"match": "text"},
            "runs": runs,
            "run_count": len(runs),
            "match_count": used,
            "truncated": truncated,
            "note": NOTE,
        }
        if self.index._search_failed:
            result["warning"] = "full-text index unavailable; text search returns no matches"
        return result

    def _resolve_record(self, label: str, value: str) -> tuple[str | None, list[str]]:
        """Resolve exact keys before unique repository-qualified candidates."""
        separator = _REPO_KEY_SEPARATORS.get(label)
        keys = {
            key
            for path in self.index.paths
            for node_type, key in zip(path.types, path.keys)
            if node_type == label
        }
        if value in keys or separator is None:
            return value, []
        qualified = sorted(key for key in keys if key.endswith(separator + value))
        if len(qualified) > 1:
            return None, qualified
        return (qualified[0] if qualified else value), []

    def __call__(
        self,
        record: Any = None,
        type: str | None = None,
        filter: str | None = None,
        text: str | None = None,
    ) -> dict[str, Any]:
        if text is not None:
            if record is not None or type is not None or filter is not None:
                raise EvidenceError(EVIDENCE_ARGS_ERROR)
            return self._text_query(text)
        if record is not None:
            if type is not None or filter is not None:
                raise EvidenceError(EVIDENCE_ARGS_ERROR)
            label, value = parse_node_ref(record, "record")
            exact = True
        else:
            if (
                type is None
                or filter is None
                or not isinstance(filter, str)
                or not 0 < len(filter) <= MAX_TEXT
            ):
                raise EvidenceError(EVIDENCE_ARGS_ERROR)
            if not isinstance(type, str) or not _NAME.fullmatch(type):
                raise EvidenceError("type must be a node type name")
            label, value, exact = type, filter, False
        if not _NAME.fullmatch(label):
            raise EvidenceError("record must name a node type")

        if exact:
            value, candidates = self._resolve_record(label, value)
            if value is None:
                names = [f"{label}:{key}" for key in candidates]
                return {
                    "query": {"type": label, "match": "record"},
                    "runs": [],
                    "run_count": 0,
                    "path_count": 0,
                    "truncated": False,
                    "candidates": names,
                    "hint": "ambiguous short key; query one of: " + ", ".join(names),
                    "note": NOTE,
                }

        matches = [p for p in self.index.paths if p.matches(label, value, exact)]
        matches.sort(key=lambda p: (p.linked_at or "", p.run_id), reverse=True)
        grouped: dict[str, list[dict[str, Any]]] = {}
        for path in matches:
            grouped.setdefault(path.run_id, []).append(path.as_path())
        runs = []
        used = 0
        truncated = False
        for run_id, paths in grouped.items():
            if len(runs) >= MAX_RESULT_RUNS:
                truncated = True
                break
            budget = MAX_RESULT_PATHS - used
            if budget <= 0:
                truncated = True
                break
            if len(paths) > budget:
                paths = paths[:budget]
                truncated = True
            runs.append({"run_id": run_id, "paths": paths})
            used += len(paths)
        return {
            "query": {"type": label, "match": "record" if exact else "filter"},
            "runs": runs,
            "run_count": len(runs),
            "path_count": used,
            "truncated": truncated,
            "note": NOTE,
        }


def register_evidence_query(proxy: Any, tool: EvidenceQueryTool) -> Any:
    """Register ``evidence_query`` as a local tool (no upstream prefix, so the
    recorder treats it as local; the write policy exempts it only as this
    function object)."""

    @proxy.tool(
        name="evidence_query",
        description=(
            "Read-only evidence from past runs, indexed only from path "
            "exports that verify against their recorded SHA-256. Input: a "
            "record ('Type:key'), or type with filter (the key, its "
            "'/'-separated prefixes, or the short component of a "
            "repository-qualified key, such as a PullRequest number), or "
            "text (a free-text incident description, e.g. 'checkout keeps "
            "restarting OOMKilled'): BM25 full-text search over the saved "
            "answer summaries, hints and fix briefs of past runs, ranked by "
            "score, each match with its run, saved date and matching "
            "snippet. Use text when you have a symptom description but no "
            "record key yet, to find similar past incidents. Exact record "
            "keys take precedence; otherwise a short key resolves only when "
            "it names one repository-qualified record. Ambiguous short keys "
            "return candidate keys. The paths and snippets are dated "
            "observations of past sessions, never current state: re-read "
            "current state before answering, and never present a past link "
            "as a cause."
        ),
    )
    async def evidence_query(
        record: dict[str, str] | str | None = None,
        type: str | None = None,
        filter: str | None = None,
        text: str | None = None,
    ) -> dict:
        return tool(record=record, type=type, filter=filter, text=text)

    return evidence_query
