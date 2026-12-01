"""Build deterministic, per-tool-call replay frames from recorded incident scenarios.

Frame source (selected by empirical comparison of ledger-only, ledger+transcript,
and proxy replay): replay the recorded ``calls.json`` sequence through the
fixture-backed proxy at export time, snapshotting the session graph after each
call.  Ledger-only and ledger+transcript cannot reconstruct off-path nodes or
``no_path`` scenarios because ``path_*.rl`` only exports nodes on a found or
partial path.

Integrity check:
  1. For any recorded answer with ``path_subgraph_file`` / ``path_subgraph_sha256``,
     the recorded ``evidence/<path_subgraph_file>`` bytes MUST hash to the exact
     ``path_subgraph_sha256`` in ``evidence/answers.jsonl``.
  2. The replayed final answer's status (``found``, ``partial``, ``missing``) and
     path nodes/hops MUST match the recorded ``answers.jsonl`` and the canonical
     subgraph inside ``evidence/<path_subgraph_file>``.  Any mismatch fails the
     export with ``DigestDriftError``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shutil
import sys
import tempfile
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import relate
import yaml
from fastmcp import Client

from .config import ProxyRuntime, RepositoryEntry, Upstream, load_settings
from .handoff import evidence_state
from .redact import redact, register_minted_id
from .resources import checkout_replay_dir, resolve_replay_config
from .snapshot import session_snapshot
from .views import compute_views

CAVEAT_TEXT = "linked, not a cause"
NO_ANSWER_LABEL = "no graph_path answer recorded"
MISSING_TIMESTAMP_STEP_MS = 1000

_HOST_PATH_RE = re.compile(
    r"(?:/private)?(?:/var/folders|/Users|/home|/tmp)/[^\s`'\"<>()\]}]+"
)
_URL_RE = re.compile(r"https?://[^\s`'\"<>()\]}]+", re.IGNORECASE)
_RUN_DIR_RE = re.compile(r"^[0-9a-f]{32}$")
_CALL_ARG_BLOCKED_KEYS = frozenset({"nodeName", "serviceAccount", "serviceAccountName"})
_CALL_ARG_REDACTED = "[redacted]"
_CALL_ARG_PROSE_KEYS = frozenset(
    {
        "proposal",
        "question",
        "notes",
        "note",
        "body",
        "message",
        "summary",
        "description",
        "reason",
        "comment",
        "text",
    }
)
_POD_LOG_EXCERPT_MARKER = "[pod log excerpt]"
_POD_LOG_SUBSTRING_MIN_LEN = 20
_POD_LOG_TOOLS = ("pods_log", "query_loki_logs", "query_loki_patterns")
_MINTED_ID_FIELDS = ("scope_id", "bundle_id", "run_id", "session_id")
_BARE_ISO_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)
_IDENTIFIER_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:@/#+^~-]+$")
_KARTO_NOTE_LINE_RE = re.compile(r"^\[(?:karto|mcgp):[^\]]*\]$")


class DigestDriftError(ValueError):
    """Raised when a scenario's recorded digest or replayed path drifts."""


def default_scenarios_dir() -> Path | None:
    """Return ``replay/scenarios`` if present in cwd or source checkout, else None."""
    cwd_candidate = Path("replay") / "scenarios"
    if cwd_candidate.is_dir():
        return cwd_candidate.resolve()
    checkout = checkout_replay_dir()
    if checkout is not None:
        candidate = checkout / "replay" / "scenarios"
        if candidate.is_dir():
            return candidate.resolve()
    return None


def discover_scenarios(scenarios_dir: str | Path) -> list[Path]:
    """Return sorted scenario directories containing ``scenario.yaml`` and ``calls.json``."""
    root = Path(scenarios_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"scenarios directory not found: {root}")
    found: list[Path] = []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if (
            entry.is_dir()
            and not entry.name.startswith(".")
            and (entry / "scenario.yaml").is_file()
            and (entry / "calls.json").is_file()
        ):
            found.append(entry)
    return found


def sanitize_export_text(text: str) -> str:
    """Redact credentials, host filesystem paths, and absolute URLs for static export."""

    def _replace_path(match: re.Match[str]) -> str:
        raw = match.group(0)
        for marker in ("/handoff/", "/evidence/", "/fixtures/"):
            idx = raw.find(marker)
            if idx != -1:
                return raw[idx + 1 :]
        return "<local-path>"

    cleaned = _HOST_PATH_RE.sub(_replace_path, text)
    cleaned = _URL_RE.sub(
        lambda m: re.sub(r"^https?://", "", m.group(0), flags=re.IGNORECASE),
        cleaned,
    )
    return redact(cleaned)


def _sanitize_value(value: Any, *, allow_ids: frozenset[str] = frozenset()) -> Any:
    if isinstance(value, str):
        if value in allow_ids and not _HOST_PATH_RE.search(value) and not _URL_RE.search(value):
            return value
        return sanitize_export_text(value)
    if isinstance(value, list):
        return [_sanitize_value(v, allow_ids=allow_ids) for v in value]
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v, allow_ids=allow_ids) for k, v in value.items()}
    return value


def _log_tool_kind(tool: str) -> str | None:
    for suffix in _POD_LOG_TOOLS:
        if tool == suffix or tool.endswith(f"_{suffix}"):
            return suffix
    return None


def _extract_returned_log_lines(tool: str, res: Any) -> list[str]:
    """Extract returned log/pattern lines from pods_log / query_loki_* results."""
    kind = _log_tool_kind(tool)
    if kind is None or getattr(res, "is_error", False):
        return []
    chunks: list[str] = []
    for item in getattr(res, "content", None) or ():
        text = getattr(item, "text", None)
        if isinstance(text, str) and text:
            chunks.append(text)
    raw_text = "\n".join(chunks).strip()
    if not raw_text:
        return []

    body_lines = raw_text.splitlines()
    while body_lines and _KARTO_NOTE_LINE_RE.fullmatch(body_lines[0].strip()):
        body_lines.pop(0)
    body = "\n".join(body_lines).strip()
    if not body:
        return []

    extracted: list[str] = []
    if kind == "query_loki_logs":
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict) and isinstance(parsed.get("data"), list):
            for entry in parsed["data"]:
                if isinstance(entry, dict) and isinstance(entry.get("line"), str):
                    extracted.extend(entry["line"].splitlines())
        else:
            extracted.extend(body.splitlines())
    elif kind == "query_loki_patterns":
        try:
            parsed = json.loads(body)
        except (json.JSONDecodeError, TypeError, ValueError):
            parsed = None
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict) and isinstance(item.get("pattern"), str):
                    pat = item["pattern"]
                    extracted.append(pat)
                    for seg in pat.split("<_>"):
                        seg_clean = seg.strip()
                        if seg_clean:
                            extracted.append(seg_clean)
        else:
            extracted.extend(body.splitlines())
    else:
        extracted.extend(body.splitlines())

    seen: set[str] = set()
    out: list[str] = []
    for line in extracted:
        cleaned = line.strip()
        if not cleaned or _KARTO_NOTE_LINE_RE.fullmatch(cleaned) or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return out


def _is_protected_identifier(text: str) -> bool:
    """Return True for structured technical identifiers (SHAs, digests, UUIDs,
    scope IDs, PR/issue refs, K8s names/namespaces, graph keys, ISO timestamps)
    that must never be replaced with ``[pod log excerpt]``."""
    cleaned = text.strip()
    if not cleaned:
        return True
    if _BARE_ISO_TS_RE.fullmatch(cleaned):
        return True
    return _IDENTIFIER_TOKEN_RE.fullmatch(cleaned) is not None


def _strip_mcp_tool_prefix(name: str) -> str:
    if name.startswith("mcp__") and name.count("__") >= 2:
        return name.split("__", 2)[2]
    return name


def _extract_minted_ids_from_dict(data: Any) -> dict[str, str]:
    if not isinstance(data, dict):
        return {}
    return {
        k: v
        for k, v in data.items()
        if k in _MINTED_ID_FIELDS and isinstance(v, str) and v
    }


def _parse_json_dict(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parsed = _parse_json_dict(item["text"])
                if parsed is not None:
                    return parsed
    return None


def _read_recorded_minted_ids(
    scenario_dir: Path,
) -> dict[tuple[str, int], dict[str, str]]:
    """Read session-minted IDs (e.g. fix_scope ``scope_id``) from ``transcript.jsonl``
    keyed by ``(tool_name, per_tool_occurrence_index)``."""
    transcript_path = scenario_dir / "transcript.jsonl"
    if not transcript_path.is_file():
        return {}

    occ_counts: dict[str, int] = {}
    tool_uses: dict[str, tuple[str, int]] = {}
    by_call: dict[tuple[str, int], dict[str, str]] = {}

    for raw_line in transcript_path.read_text(encoding="utf-8").splitlines():
        if not raw_line.strip():
            continue
        try:
            entry = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        msg = entry.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue

        if entry.get("type") == "assistant":
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tuid = block.get("id")
                tname = block.get("name")
                if not isinstance(tuid, str) or not isinstance(tname, str):
                    continue
                short = _strip_mcp_tool_prefix(tname)
                occ = occ_counts.get(short, 0)
                occ_counts[short] = occ + 1
                tool_uses[tuid] = (short, occ)
        elif entry.get("type") == "user":
            tur = entry.get("tool_use_result")
            tur_structured = (
                tur.get("structuredContent") if isinstance(tur, dict) else None
            )
            result_blocks = [
                b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"
            ]
            for block in result_blocks:
                tuid = block.get("tool_use_id")
                if not isinstance(tuid, str) or tuid not in tool_uses:
                    continue
                if block.get("is_error"):
                    continue
                payload = _parse_json_dict(block.get("content"))
                if payload is None and len(result_blocks) == 1:
                    payload = _parse_json_dict(tur_structured)
                minted = _extract_minted_ids_from_dict(payload)
                if minted:
                    by_call[tool_uses[tuid]] = minted

    return by_call


def _extract_replayed_minted_ids(res: Any) -> dict[str, str]:
    if getattr(res, "is_error", False):
        return {}
    sc = getattr(res, "structured_content", None)
    minted = _extract_minted_ids_from_dict(sc)
    if minted:
        return minted
    for item in getattr(res, "content", None) or ():
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            parsed = _parse_json_dict(text)
            minted = _extract_minted_ids_from_dict(parsed)
            if minted:
                return minted
    return {}


def _rebind_call_arguments(value: Any, id_map: dict[str, str]) -> Any:
    """Substitute recorded session-minted IDs with their replay-minted equivalents."""
    if isinstance(value, str):
        if value in id_map:
            return id_map[value]
        rebound = value
        for old_id, new_id in id_map.items():
            if len(old_id) >= 16 and old_id in rebound:
                rebound = rebound.replace(old_id, new_id)
        return rebound
    if isinstance(value, list):
        return [_rebind_call_arguments(v, id_map) for v in value]
    if isinstance(value, dict):
        return {k: _rebind_call_arguments(v, id_map) for k, v in value.items()}
    return value


class _PodLogScrubber:
    """Replace returned pod/Loki log lines (or >=20-char substrings) with a marker."""

    def __init__(
        self,
        lines: list[str] | tuple[str, ...],
        *,
        min_len: int = _POD_LOG_SUBSTRING_MIN_LEN,
    ) -> None:
        self.min_len = min_len
        self.lines: tuple[str, ...] = tuple(
            dict.fromkeys(line.strip() for line in lines if line and line.strip())
        )
        self.short_lines: tuple[str, ...] = tuple(
            line
            for line in self.lines
            if 8 <= len(line) < min_len and not _is_protected_identifier(line)
        )
        gram_index: dict[str, list[tuple[int, int]]] = {}
        for idx, line in enumerate(self.lines):
            if len(line) < min_len:
                continue
            for pos in range(len(line) - min_len + 1):
                gram = line[pos : pos + min_len]
                gram_index.setdefault(gram, []).append((idx, pos))
        self._gram_index = gram_index

    def scrub(self, text: str) -> str:
        if not self.lines or not text or _is_protected_identifier(text):
            return text
        n = len(text)
        spans: list[tuple[int, int]] = []
        if self._gram_index and n >= self.min_len:
            i = 0
            min_len = self.min_len
            while i <= n - min_len:
                hits = self._gram_index.get(text[i : i + min_len])
                if not hits:
                    i += 1
                    continue
                best_end = i + min_len
                for line_idx, pos in hits:
                    line = self.lines[line_idx]
                    j = i + min_len
                    k = pos + min_len
                    line_len = len(line)
                    while j < n and k < line_len and text[j] == line[k]:
                        j += 1
                        k += 1
                    if j > best_end:
                        best_end = j
                start, end = i, best_end
                if start > 0 and text[start - 1].isalnum() and text[start].isalnum():
                    while start < end and text[start].isalnum():
                        start += 1
                if end < n and end > start and text[end - 1].isalnum() and text[end].isalnum():
                    while end > start and text[end - 1].isalnum():
                        end -= 1
                while start < end and text[start].isspace():
                    start += 1
                while end > start and text[end - 1].isspace():
                    end -= 1
                matched = text[start:end]
                if len(matched) >= min_len and not _is_protected_identifier(matched):
                    spans.append((start, end))
                    i = best_end
                else:
                    i += 1

        for short_line in self.short_lines:
            search_from = 0
            while True:
                idx = text.find(short_line, search_from)
                if idx == -1:
                    break
                spans.append((idx, idx + len(short_line)))
                search_from = idx + len(short_line)

        if not spans:
            return text

        spans.sort()
        merged: list[tuple[int, int]] = []
        for start, end in spans:
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))

        parts: list[str] = []
        cursor = 0
        for start, end in merged:
            if start > cursor:
                parts.append(text[cursor:start])
            parts.append(_POD_LOG_EXCERPT_MARKER)
            cursor = end
        if cursor < n:
            parts.append(text[cursor:])
        return "".join(parts)


def _scrub_log_excerpts_in_value(
    value: Any,
    scrubber: _PodLogScrubber,
    *,
    in_prose_field: bool = False,
) -> Any:
    """Scrub pod-log excerpts only from free-text prose argument fields, never
    from structured identifier fields such as ``sha``, ``name``, or ``scope_id``."""
    if isinstance(value, str):
        return scrubber.scrub(value) if in_prose_field else value
    if isinstance(value, list):
        return [
            _scrub_log_excerpts_in_value(v, scrubber, in_prose_field=in_prose_field)
            for v in value
        ]
    if isinstance(value, dict):
        return {
            k: _scrub_log_excerpts_in_value(
                v,
                scrubber,
                in_prose_field=in_prose_field or (str(k) in _CALL_ARG_PROSE_KEYS),
            )
            for k, v in value.items()
        }
    return value


def _sanitize_call_arguments(
    value: Any,
    *,
    log_scrubber: _PodLogScrubber | None = None,
    in_prose_field: bool = False,
) -> Any:
    """Sanitize tool-call arguments for the call strip without weakening export scans.

    Resource-kind metadata such as ``kind="Secret"`` on a refused
    ``kubernetes_resources_get`` is request context, not Secret contents, and
    is kept so the replay shows that a Secret read was refused;
    ``assert_export_safe`` allows only scalar reference dicts and still
    rejects actual Secret payloads. Workload-identity keys and non-controller
    usernames are redacted in place, and excerpts matching returned pod/Loki
    log lines in prose fields are replaced with ``[pod log excerpt]``.
    """
    if isinstance(value, str):
        cleaned = sanitize_export_text(value)
        if log_scrubber is not None and in_prose_field:
            return log_scrubber.scrub(cleaned)
        return cleaned
    if isinstance(value, list):
        return [
            _sanitize_call_arguments(
                v, log_scrubber=log_scrubber, in_prose_field=in_prose_field
            )
            for v in value
        ]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            k = str(raw_k)
            if k in _CALL_ARG_BLOCKED_KEYS:
                out[f"{k}_redacted"] = _CALL_ARG_REDACTED
            elif k == "username" and raw_v != "controller":
                out[k] = _CALL_ARG_REDACTED
            else:
                out[k] = _sanitize_call_arguments(
                    raw_v,
                    log_scrubber=log_scrubber,
                    in_prose_field=in_prose_field or (k in _CALL_ARG_PROSE_KEYS),
                )
        return out
    return value


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def _node_id(node: dict[str, Any]) -> str:
    label = node["labels"][0] if node.get("labels") else ""
    key = (node.get("props") or {}).get("key", "")
    return f"{label}:{key}"


def _edge_id(edge: dict[str, Any]) -> str:
    fr = edge.get("from") or {}
    to = edge.get("to") or {}
    return f"{edge.get('type', '')}|{fr.get('type', '')}:{fr.get('key', '')}|{to.get('type', '')}:{to.get('key', '')}"


def _canonical_node(node: dict[str, Any]) -> dict[str, Any]:
    return {
        "labels": list(node.get("labels") or []),
        "props": dict(node.get("props") or {}),
    }


def _canonical_edge(edge: dict[str, Any]) -> dict[str, Any]:
    props = dict(edge.get("props") or {})
    if isinstance(props.get("call_ids"), list):
        props["call_ids"] = sorted(str(c) for c in props["call_ids"])
    return {
        "type": edge.get("type", ""),
        "from": dict(edge.get("from") or {}),
        "to": dict(edge.get("to") or {}),
        "props": props,
    }


def _locate_evidence_dir(scenario_dir: Path) -> Path | None:
    ev = scenario_dir / "evidence"
    if not ev.is_dir():
        return None
    if (ev / "answers.jsonl").is_file() or (ev / "calls.jsonl").is_file() or (ev / "policy.jsonl").is_file():
        return ev
    run_dirs = [
        p for p in sorted(ev.iterdir(), key=lambda p: p.name)
        if p.is_dir() and _RUN_DIR_RE.fullmatch(p.name)
    ]
    if len(run_dirs) == 1:
        return run_dirs[0]
    for candidate in run_dirs:
        if (candidate / "answers.jsonl").is_file():
            return candidate
    return ev


def _read_recorded_answers(evidence_dir: Path | None) -> list[dict[str, Any]]:
    if evidence_dir is None:
        return []
    answers_path = evidence_dir / "answers.jsonl"
    if not answers_path.is_file():
        return []
    return [
        json.loads(line)
        for line in answers_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _recorded_action_check_refs(evidence_dir: Path | None) -> dict[str, dict[str, Any]]:
    """Frozen recorded action_check digests, keyed by check file name.

    The replayed action_check file embeds a wall-clock checked_at, so its bytes
    (and digest) differ between exports; the static Incidents export cites the
    recorded digest instead, verified against the recorded file here.
    """
    refs: dict[str, dict[str, Any]] = {}
    if evidence_dir is None:
        return refs
    policy_file = evidence_dir / "policy.jsonl"
    if not policy_file.is_file():
        return refs
    for line in policy_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict) or rec.get("record") != "action_check":
            continue
        check_file = rec.get("check_file")
        digest = rec.get("check_sha256")
        if not isinstance(check_file, str) or not isinstance(digest, str):
            continue
        candidate = evidence_dir / check_file
        verified = (
            candidate.is_file()
            and hashlib.sha256(candidate.read_bytes()).hexdigest() == digest
        )
        refs[check_file] = {"sha256": digest, "verified": verified}
    return refs


def _normalize_static_tabs(
    scenario_id: str, tabs: dict[str, Any], det_run_id: str
) -> dict[str, Any]:
    """Pin a scenario's replayed Incidents data to deterministic values.

    The replayed ledger carries wall-clock answered_at/checked_at and random
    scope ids; pin them to the replay's call times (same convention as the
    scripted demo export). Path digests cite the frozen recorded ledger,
    verified before the replay ran. Seeded past runs keep their own frozen
    timestamps; only measured durations are omitted.
    """
    started_iso = tabs["started_iso"]
    ended_iso = tabs["ended_iso"]
    incidents = tabs["incidents"]
    details = tabs["incident_details"]
    answered_times = tabs["answered_times"]
    det_answer_times = tabs["det_answer_times"]
    action_times = tabs["action_check_times"]
    recorded_digests = tabs["recorded_answer_digests"]
    recorded_checks = tabs["recorded_action_checks"]

    def null_timing(item: dict[str, Any]) -> None:
        for timing in (item.get("timing"), (item.get("checked") or {}).get("timing")):
            if isinstance(timing, dict):
                for field in ("wall_ms", "upstream_ms", "proxy_ms", "agent_ms", "overlap_ms"):
                    timing[field] = None

    def pin_checks(item: dict[str, Any]) -> None:
        checks = item.get("action_checks")
        if not isinstance(checks, list):
            return
        for j, check in enumerate(checks):
            if not isinstance(check, dict):
                continue
            check["scope_id"] = tabs["scope_id"]
            check["checked_at"] = action_times[j] if j < len(action_times) else started_iso
            ref = recorded_checks.get(check.get("check_file"))
            if isinstance(ref, dict) and ref.get("verified"):
                check["check_sha256"] = ref["sha256"]
                check["verification"] = "verified"
            else:
                check["check_sha256"] = None
                check["verification"] = "unverified"

    for item in incidents.get("incidents", []):
        null_timing(item)
        if item.get("run_id") != det_run_id:
            continue
        item["started_at"] = started_iso
        item["ended_at"] = ended_iso
        if isinstance(item.get("checked"), dict):
            item["checked"]["started_at"] = started_iso
            item["checked"]["ended_at"] = ended_iso
        pin_checks(item)
    incidents["static"] = True
    incidents["scenario"] = scenario_id

    for run_id, detail in details.items():
        null_timing(detail)
        detail["static"] = True
        detail["scenario"] = scenario_id
        if run_id != det_run_id:
            continue
        detail["started_at"] = started_iso
        detail["ended_at"] = ended_iso
        if isinstance(detail.get("checked"), dict):
            detail["checked"]["started_at"] = started_iso
            detail["checked"]["ended_at"] = ended_iso
        for i, entry in enumerate(detail.get("answers", [])):
            ans = entry.get("answer")
            if not isinstance(ans, dict):
                continue
            ans["session_started_at"] = started_iso
            ans["answered_at"] = (
                det_answer_times[i] if i < len(det_answer_times) else started_iso
            )
            digest = recorded_digests[i] if i < len(recorded_digests) else None
            if isinstance(digest, str) and digest:
                ans["path_subgraph_sha256"] = digest
            else:
                ans["path_subgraph_sha256"] = None
                entry["verification"] = "unverified"
            snap = entry.get("snapshot")
            if isinstance(snap, dict):
                snap["path_subgraph_sha256"] = ans["path_subgraph_sha256"]
                if isinstance(snap.get("nodes"), list):
                    snap["nodes"].sort(
                        key=lambda n: json.dumps(n, sort_keys=True, ensure_ascii=False)
                    )
                if isinstance(snap.get("edges"), list):
                    snap["edges"].sort(
                        key=lambda e: json.dumps(e, sort_keys=True, ensure_ascii=False)
                    )
        for route in detail.get("routes", []):
            if isinstance(route, dict):
                route["recorded_at"] = answered_times.get(
                    route.get("recorded_at"), started_iso
                )
        pin_checks(detail)

    return {
        "connections_projection": tabs["connections_projection"],
        "incidents": incidents,
        "incident_details": details,
    }


def _canonical_rl_path_signature(rl_path: Path) -> dict[str, Any]:
    """Read a ``path_*.rl`` store and return its deterministic logical node/edge keys."""
    db = relate.connect(str(rl_path), read_only=True)
    try:
        raw_nodes = db.execute(
            "MATCH (n) RETURN labels(n) AS labels, properties(n) AS props"
        ).fetchall()
        raw_edges = db.execute(
            """
            MATCH (a)-[r]->(b)
            RETURN type(r) AS type, labels(a)[0] AS ft, a.key AS fk,
                   labels(b)[0] AS tt, b.key AS tk, properties(r) AS props
            """
        ).fetchall()
    finally:
        db.close()

    entity_nodes = sorted(
        (n["labels"][0], str((n["props"] or {}).get("key", "")))
        for n in raw_nodes
        if n.get("labels") and n["labels"][0] not in ("ToolCall", "LedgerMeta")
    )
    entity_edges = sorted(
        (e["type"], e["ft"], str(e["fk"]), e["tt"], str(e["tk"]))
        for e in raw_edges
        if e["type"] != "OBSERVED" and e["ft"] != "ToolCall" and e["tt"] != "ToolCall"
    )
    return {"nodes": entity_nodes, "edges": entity_edges}


def _answer_signature(answer: dict[str, Any] | None) -> dict[str, Any] | None:
    if answer is None:
        return None
    missing = answer.get("missing") if isinstance(answer.get("missing"), dict) else None
    return {
        "found": bool(answer.get("found")),
        "partial": bool(answer.get("partial")),
        "nodes": [(n["type"], n["key"]) for n in (answer.get("nodes") or [])],
        "hops": [
            (h["edge_type"], h["from"]["type"], h["from"]["key"], h["to"]["type"], h["to"]["key"])
            for h in (answer.get("hops") or [])
        ],
        "missing": (
            (missing.get("type"), missing.get("record"))
            if missing is not None
            else None
        ),
    }


def _resolve_scenario_relpath(raw: str, scenario_dir: Path) -> Path:
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate
    local = (scenario_dir / candidate).resolve()
    if local.exists():
        return local
    checkout = checkout_replay_dir()
    if checkout is not None:
        from_root = (checkout / candidate).resolve()
        if from_root.exists():
            return from_root
    return local


def _build_replay_settings(
    scenario_dir: Path,
    meta: dict[str, Any],
    calls: list[dict[str, Any]],
    config: str | Path | None,
    evidence_root: Path,
) -> Any:
    config_path, _ = resolve_replay_config(config)
    settings = load_settings(config_path)
    proxy_cfg = meta.get("proxy_config") if isinstance(meta.get("proxy_config"), dict) else {}

    # Determine optional fixture directory override from scenario.yaml / proxy_config or local fixtures/
    fixture_dir: Path | None = None
    raw_fixture_dir = proxy_cfg.get("fixture_dir") or meta.get("fixture_dir")
    if raw_fixture_dir:
        fixture_dir = _resolve_scenario_relpath(str(raw_fixture_dir), scenario_dir)
    elif (scenario_dir / "fixtures").is_dir():
        fixture_dir = (scenario_dir / "fixtures").resolve()

    # Optional post-fix restart log (e.g. scenario 10: action_check)
    restart_log: Path | None = None
    raw_restart_log = proxy_cfg.get("restart_log") or meta.get("restart_log")
    if raw_restart_log:
        restart_log = _resolve_scenario_relpath(str(raw_restart_log), scenario_dir)

    # Ensure python executable is sys.executable and attach --fixture-dir / --restart-log when set
    def _fix_cmd(name: str, cmd: tuple[str, ...]) -> tuple[str, ...]:
        if not cmd:
            return cmd
        parts = list(cmd)
        if parts[0] in ("python", "python3") or parts[0].endswith("/python"):
            parts[0] = sys.executable
        if fixture_dir is not None and "--fixture-dir" not in parts and "--fixtures-dir" not in parts:
            parts.extend(["--fixture-dir", str(fixture_dir)])
        if restart_log is not None and name in ("kubernetes", "grafana") and "--restart-log" not in parts:
            parts.extend(["--restart-log", str(restart_log)])
        return tuple(parts)

    upstreams = [
        replace(u, command=_fix_cmd(u.name, u.command)) if u.command else u
        for u in settings.upstreams
    ]
    existing_names = {u.name for u in upstreams}
    tool_names = [str(c.get("tool", "")) for c in calls]
    requested_extras = {
        str(name)
        for name in (proxy_cfg.get("extra_upstreams") or meta.get("extra_upstreams") or [])
    }

    # Wire optional fixture stubs (hubble, registry) if listed in proxy_config.extra_upstreams or called
    for extra_name, prefix_checks in (
        ("hubble", ("hubble_",)),
        ("registry", ("registry_", "oci_registry_")),
    ):
        if extra_name not in existing_names and (
            extra_name in requested_extras
            or any(t.startswith(p) for t in tool_names for p in prefix_checks)
        ):
            cmd = [sys.executable, "-m", "karto.stubs.fixtures", extra_name]
            if fixture_dir is not None:
                cmd.extend(["--fixture-dir", str(fixture_dir)])
            upstreams.append(
                Upstream(
                    name=extra_name,
                    prefix=extra_name,
                    command=tuple(cmd),
                    url=None,
                    env={},
                )
            )
            existing_names.add(extra_name)

    # Configure repositories from proxy_config / scenario.yaml or default when fix_scope is invoked
    repos = settings.repositories
    raw_repos = proxy_cfg.get("repositories") or meta.get("repositories")
    raw_repo = proxy_cfg.get("repository") or meta.get("repository")
    if isinstance(raw_repos, list) and raw_repos:
        parsed_repos: list[RepositoryEntry] = []
        for item in raw_repos:
            if isinstance(item, str):
                parsed_repos.append(RepositoryEntry(item, "app"))
            elif isinstance(item, dict) and item.get("name"):
                parsed_repos.append(
                    RepositoryEntry(str(item["name"]), str(item.get("role", "app")))
                )
        if parsed_repos:
            repos = tuple(parsed_repos)
    elif raw_repo:
        repos = (RepositoryEntry(str(raw_repo), "app"),)
    elif not repos and any(t == "fix_scope" for t in tool_names):
        repos = (RepositoryEntry("demo/shop", "app"),)

    return replace(
        settings,
        upstreams=tuple(upstreams),
        evidence_root=evidence_root.resolve(),
        repositories=repos,
    )


def _seed_past_evidence(scenario_dir: Path, meta: dict[str, Any], evidence_root: Path) -> None:
    """Copy optional seeded past runs (e.g. scenario 06 BM25) into the replay evidence root."""
    seed_src: Path | None = None
    if meta.get("seed_evidence"):
        candidate = Path(str(meta["seed_evidence"]))
        seed_src = candidate if candidate.is_absolute() else (scenario_dir / candidate).resolve()
    elif (scenario_dir / "seed_evidence").is_dir():
        seed_src = (scenario_dir / "seed_evidence").resolve()
    if seed_src is None or not seed_src.is_dir():
        return
    evidence_root.mkdir(parents=True, exist_ok=True)
    for item in sorted(seed_src.iterdir(), key=lambda p: p.name):
        dest = evidence_root / item.name
        if item.is_dir():
            shutil.copytree(item, dest, dirs_exist_ok=True)
        elif item.is_file():
            shutil.copy2(item, dest)


def _resolve_call_times(
    calls: list[dict[str, Any]],
    fallback_origin: datetime,
) -> tuple[datetime, list[tuple[int, datetime]]]:
    """Return ``(origin_dt, [(t_ms, call_dt), ...])`` with guaranteed monotonic ``t_ms``.

    - Fully timed scenarios keep exact ``started_at - first_started_at`` offsets
      (clamped against clock skew so ``t_ms`` never moves backward).
    - Leading untimed calls before the first timed call ``k0`` shift ``origin_dt``
      back by ``k0 * MISSING_TIMESTAMP_STEP_MS`` so leading untimed calls advance
      by 1 s steps into the first timed call.
    - Interior untimed calls between two timed calls are evenly interpolated
      between ``prev_t`` and the next timed offset (when ``next_t >= prev_t``).
    - Trailing untimed calls (or all-untimed scenarios) advance by
      ``prev_t + MISSING_TIMESTAMP_STEP_MS`` (starting at 0 ms for call 0).
    """
    parsed = [_parse_iso(c.get("started_at")) for c in calls]
    first_timed_idx = next((i for i, dt in enumerate(parsed) if dt is not None), None)
    if first_timed_idx is None:
        origin_dt = fallback_origin
        return origin_dt, [
            (i * MISSING_TIMESTAMP_STEP_MS, origin_dt + timedelta(milliseconds=i * MISSING_TIMESTAMP_STEP_MS))
            for i in range(len(calls))
        ]

    first_dt = parsed[first_timed_idx]
    assert first_dt is not None
    origin_dt = first_dt - timedelta(milliseconds=first_timed_idx * MISSING_TIMESTAMP_STEP_MS)

    result: list[tuple[int, datetime]] = []
    prev_t = 0
    n = len(calls)
    for i, dt in enumerate(parsed):
        if dt is not None:
            raw_t = int(round((dt - origin_dt).total_seconds() * 1000))
            t_ms = max(prev_t, raw_t)
            call_dt = origin_dt + timedelta(milliseconds=t_ms)
        elif i == 0:
            t_ms = 0
            call_dt = origin_dt
        else:
            # Find next timed call to avoid overshooting it.
            next_timed = next(
                (
                    (j, int(round((parsed[j] - origin_dt).total_seconds() * 1000)))
                    for j in range(i + 1, n)
                    if parsed[j] is not None
                ),
                None,
            )
            if next_timed is not None and next_timed[1] >= prev_t:
                j, next_t = next_timed
                remaining_steps = j - (i - 1)
                t_ms = prev_t + int(round((next_t - prev_t) / remaining_steps))
                t_ms = min(max(prev_t, t_ms), next_t)
            else:
                t_ms = prev_t + MISSING_TIMESTAMP_STEP_MS
            call_dt = origin_dt + timedelta(milliseconds=t_ms)
        prev_t = t_ms
        result.append((t_ms, call_dt))
    return origin_dt, result


def _derive_recorded_outcome(recorded_final: dict[str, Any] | None) -> Any:
    if recorded_final is None:
        return "no graph_path answer"
    outcome: dict[str, Any] = {
        "start": recorded_final.get("start"),
        "end": recorded_final.get("end"),
        "found": bool(recorded_final.get("found")),
        "partial": bool(recorded_final.get("partial")),
        "hops": len(recorded_final.get("hops") or []),
    }
    if recorded_final.get("partial") and isinstance(recorded_final.get("missing"), dict):
        outcome["missing"] = recorded_final["missing"].get("record")
    return outcome


def _parse_unsupported_claims(raw: Any) -> list[dict[str, str]]:
    """Defensively normalize ``answer_unsupported_claims`` to ``[{quote, reason?}]``."""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append({"quote": sanitize_export_text(item.strip())})
        elif isinstance(item, dict):
            text = item.get("quote") or item.get("sentence") or item.get("text") or item.get("claim")
            if isinstance(text, str) and text.strip():
                entry: dict[str, str] = {"quote": sanitize_export_text(text.strip())}
                reason = item.get("reason")
                if isinstance(reason, str) and reason.strip():
                    entry["reason"] = sanitize_export_text(reason.strip())
                out.append(entry)
    return out


def _normalize_answer_for_export(
    answer: dict[str, Any],
    *,
    question: str,
    started_iso: str,
    answered_iso: str,
    verified_sha256: str | None,
    verified_file: str | None,
) -> dict[str, Any]:
    out = dict(answer)
    out["question"] = out.get("question") or question
    out["session_started_at"] = started_iso
    out["answered_at"] = answered_iso
    if verified_sha256 is not None:
        out["path_subgraph_sha256"] = verified_sha256
    if verified_file is not None:
        out["path_subgraph_file"] = verified_file
    return out


def export_scenario_frames(
    scenario_dir: str | Path,
    *,
    config: str | Path | None = None,
) -> dict[str, Any]:
    """Replay a recorded scenario directory and return a deterministic frame payload.

    Raises ``DigestDriftError`` if the recorded ``answers.jsonl`` digest does not
    match ``evidence/<path_subgraph_file>`` or if the replayed final path differs
    from the recorded ledger.
    """
    scen_path = Path(scenario_dir).resolve(strict=True)
    meta_raw = yaml.safe_load((scen_path / "scenario.yaml").read_text(encoding="utf-8"))
    if not isinstance(meta_raw, dict):
        raise ValueError(f"invalid scenario.yaml in {scen_path}")
    scenario_id = str(meta_raw.get("id") or scen_path.name)
    title = str(meta_raw.get("title") or scenario_id)
    question = str(meta_raw.get("question") or "")
    expected = str(meta_raw.get("expected") or meta_raw.get("expected_outcome") or "")
    intent = sanitize_export_text(str(meta_raw.get("intent") or "")).strip()
    raw_recorded_outcome = meta_raw.get("recorded_outcome")
    answer_unsupported_claims = _parse_unsupported_claims(
        meta_raw.get("answer_unsupported_claims")
    )
    kind = str(meta_raw.get("kind") or "positive")
    raw_note = meta_raw.get("note")
    if "note" in meta_raw and not isinstance(raw_note, str):
        raise ValueError(f"invalid note in scenario.yaml in {scen_path}")
    note = sanitize_export_text(raw_note).strip() if raw_note else ""
    eval_id = meta_raw.get("eval_id")
    model = str(meta_raw.get("model") or "")
    recorded_at = str(meta_raw.get("recorded_at") or "")

    calls_raw = json.loads((scen_path / "calls.json").read_text(encoding="utf-8"))
    if not isinstance(calls_raw, list):
        raise ValueError(f"invalid calls.json in {scen_path}")
    calls = sorted(calls_raw, key=lambda c: int(c.get("seq", 0)))

    def _confine_evidence(path: Path, *, label: str) -> Path:
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise DigestDriftError(f"{scenario_id}: {label} missing or unreadable") from exc
        if not resolved.is_relative_to(scen_path):
            raise DigestDriftError(f"{scenario_id}: {label} escapes scenario directory")
        return resolved

    raw_ev_entry = scen_path / "evidence"
    if raw_ev_entry.is_symlink():
        _confine_evidence(raw_ev_entry, label="evidence directory")
    evidence_dir = _locate_evidence_dir(scen_path)
    if evidence_dir is not None:
        evidence_dir = _confine_evidence(evidence_dir, label="evidence directory")
        answers_candidate = evidence_dir / "answers.jsonl"
        if answers_candidate.exists() or answers_candidate.is_symlink():
            resolved_answers = _confine_evidence(answers_candidate, label="answers.jsonl")
            if not resolved_answers.is_relative_to(evidence_dir):
                raise DigestDriftError(f"{scenario_id}: answers.jsonl escapes evidence directory")
    recorded_answers = _read_recorded_answers(evidence_dir)
    recorded_final = recorded_answers[-1] if recorded_answers else None

    # 1. Verify frozen path_*.rl file hashes against frozen answers.jsonl
    #    using the existing verify-evidence helper (handoff.evidence_state).
    recorded_digests: list[str | None] = []
    recorded_rl_sigs: list[dict[str, Any] | None] = []
    for rec in recorded_answers:
        fname = rec.get("path_subgraph_file")
        expected_sha = rec.get("path_subgraph_sha256")
        if rec.get("found") or rec.get("partial"):
            if not fname or not expected_sha:
                raise DigestDriftError(
                    f"{scenario_id}: recorded answer missing path_subgraph_file or path_subgraph_sha256"
                )
            if Path(fname).name != fname:
                raise DigestDriftError(
                    f"{scenario_id}: invalid path_subgraph_file: {fname}"
                )
            if evidence_dir is None:
                raise DigestDriftError(
                    f"{scenario_id}: recorded path file missing: {fname}"
                )
            rl_candidate = evidence_dir / fname
            if rl_candidate.exists() or rl_candidate.is_symlink():
                rl_path = _confine_evidence(rl_candidate, label=fname)
                if not rl_path.is_relative_to(evidence_dir):
                    raise DigestDriftError(
                        f"{scenario_id}: {fname} escapes evidence directory"
                    )
            else:
                rl_path = rl_candidate
            state, actual_sha = evidence_state(rl_path, expected_sha)
            if state == "missing":
                raise DigestDriftError(
                    f"{scenario_id}: recorded path file missing: {fname}"
                )
            if state != "ok":
                raise DigestDriftError(
                    f"{scenario_id}: digest drift in {fname}: answers.jsonl has "
                    f"{expected_sha}, file hashes to {actual_sha}"
                )
            recorded_digests.append(expected_sha)
            recorded_rl_sigs.append(_canonical_rl_path_signature(rl_path))
        else:
            if expected_sha is not None:
                raise DigestDriftError(
                    f"{scenario_id}: no-path answer unexpectedly carries digest {expected_sha}"
                )
            recorded_digests.append(None)
            recorded_rl_sigs.append(None)

    # Determine monotonic elapsed times across timed and untimed calls
    fallback_origin = _parse_iso(recorded_at) or datetime(2026, 11, 15, 10, 8, 0, tzinfo=UTC)
    origin_dt, call_times = _resolve_call_times(calls, fallback_origin)
    started_iso = origin_dt.isoformat().replace("+00:00", "Z")

    det_run_id = register_minted_id(
        uuid.uuid5(uuid.NAMESPACE_OID, f"karto-scenario-replay:{scenario_id}").hex
    )

    recorded_minted_by_call = _read_recorded_minted_ids(scen_path)

    async def _run_replay() -> tuple[list[dict[str, Any]], dict[str, str], list[dict[str, Any]], dict[str, Any] | None, dict[str, Any], dict[str, Any]]:
        with tempfile.TemporaryDirectory(prefix="karto-scen-replay-") as tmp_s:
            tmp = Path(tmp_s).resolve()
            ev_root = tmp / "evidence"
            _seed_past_evidence(scen_path, meta_raw, ev_root)
            settings = _build_replay_settings(scen_path, meta_raw, calls, config, ev_root)
            runtime = ProxyRuntime(settings)
            runtime.run_id = det_run_id
            runtime.ledger.session_id = det_run_id
            runtime.ledger.directory = ev_root / det_run_id
            runtime.ledger.started_at = started_iso
            runtime.fix_scope.run_id = det_run_id

            current_call_ctx: dict[str, Any] = {
                "seq": 0,
                "call_id": "call-0000",
                "called_at": origin_dt,
                "sub_index": 0,
            }
            orig_process = runtime.recorder.processor

            def det_process(record: Any) -> None:
                current_call_ctx["sub_index"] += 1
                cid = current_call_ctx["call_id"]
                if current_call_ctx["sub_index"] > 1:
                    cid = f"{cid}-{current_call_ctx['sub_index']}"
                result_val = record.result
                if isinstance(result_val, dict) and result_val.get("call_id") == record.call_id:
                    result_val = {**result_val, "call_id": cid}
                det_record = replace(
                    record,
                    call_id=cid,
                    called_at=current_call_ctx["called_at"],
                    result=result_val,
                )
                if orig_process is not None:
                    orig_process(det_record)

            runtime.recorder.processor = det_process

            # Pin refusal identity/time at the guard callback so BOTH the
            # mapper's refused-call record and the ledger's policy.jsonl
            # write_refused record carry the deterministic call id and time.
            orig_on_refused = runtime.guard.on_refused

            def det_on_refused(refusal: Any) -> None:
                current_call_ctx["sub_index"] += 1
                cid = current_call_ctx["call_id"]
                if current_call_ctx["sub_index"] > 1:
                    cid = f"{cid}-{current_call_ctx['sub_index']}"
                iso = current_call_ctx["called_at"].isoformat().replace("+00:00", "Z")
                if orig_on_refused is not None:
                    orig_on_refused(replace(refusal, call_id=cid, refused_at=iso))

            runtime.guard.on_refused = det_on_refused

            prev_nodes: dict[str, dict[str, Any]] = {}
            prev_edges: dict[str, dict[str, Any]] = {}
            prev_join_stats: dict[str, Any] | None = None
            prev_answer: dict[str, Any] | None = None
            prev_fix_scope: dict[str, Any] | None = None
            frames: list[dict[str, Any]] = []
            replayed_answers: list[dict[str, Any]] = []
            returned_log_lines: list[str] = []
            id_rebind_map: dict[str, str] = {}
            tool_occ_counts: dict[str, int] = {}
            last_answer_count = 0
            type_labels: dict[str, str] = {}
            # The ledger writes wall-clock answered_at/checked_at; map them back
            # to pinned replay call times for the per-scenario Incidents export.
            det_answer_times: list[str] = []
            answered_times: dict[str, str] = {}
            action_check_times: list[str] = []

            try:
                async with Client(runtime.proxy) as client:
                    for idx, call in enumerate(calls, start=1):
                        seq = int(call.get("seq", idx))
                        tool = str(call.get("tool", ""))
                        arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
                        tool_occ = tool_occ_counts.get(tool, 0)
                        tool_occ_counts[tool] = tool_occ + 1
                        recorded_is_error_opt = (
                            bool(call["is_error"])
                            if "is_error" in call and call.get("is_error") is not None
                            else None
                        )
                        exec_arguments = _rebind_call_arguments(arguments, id_rebind_map)
                        start_dt = _parse_iso(call.get("started_at"))
                        end_dt = _parse_iso(call.get("ended_at"))
                        t_ms, call_dt = call_times[idx - 1]
                        duration_ms: int | None = None
                        if start_dt is not None and end_dt is not None:
                            duration_ms = max(0, int(round((end_dt - start_dt).total_seconds() * 1000)))

                        call_id = f"call-{seq:04d}"
                        current_call_ctx["seq"] = seq
                        current_call_ctx["call_id"] = call_id
                        current_call_ctx["called_at"] = call_dt
                        current_call_ctx["sub_index"] = 0
                        if tool == "action_check" or tool.endswith("_action_check"):
                            action_check_times.append(
                                call_dt.isoformat().replace("+00:00", "Z")
                            )

                        res = await client.call_tool(tool, exec_arguments, raise_on_error=False)
                        replayed_is_error = bool(res.is_error)
                        if (
                            recorded_is_error_opt is not None
                            and replayed_is_error != recorded_is_error_opt
                        ):
                            raise DigestDriftError(
                                f"{scenario_id}: call #{seq} ({tool}) is_error drifted: "
                                f"recorded={recorded_is_error_opt} replayed={replayed_is_error}"
                            )
                        replayed_minted = _extract_replayed_minted_ids(res)
                        if replayed_minted:
                            recorded_minted = recorded_minted_by_call.get((tool, tool_occ), {})
                            for field, rep_val in replayed_minted.items():
                                rec_val = recorded_minted.get(field)
                                if rec_val:
                                    id_rebind_map[rec_val] = rep_val
                        returned_log_lines.extend(_extract_returned_log_lines(tool, res))
                        snap = session_snapshot(runtime)
                        type_labels = dict(snap.get("type_labels") or {})

                        # Track new answer records written to answers.jsonl during this call
                        ans_file = runtime.ledger.directory / "answers.jsonl"
                        if ans_file.is_file():
                            cur_ans = [
                                json.loads(line)
                                for line in ans_file.read_text(encoding="utf-8").splitlines()
                                if line.strip()
                            ]
                            if len(cur_ans) > last_answer_count:
                                replayed_answers.extend(cur_ans[last_answer_count:])
                                last_answer_count = len(cur_ans)

                        source_call = {"seq": seq, "call_id": call_id, "tool": tool}

                        cur_nodes: dict[str, dict[str, Any]] = {}
                        for raw_n in snap.get("nodes", []):
                            cn = _canonical_node(raw_n)
                            cur_nodes[_node_id(cn)] = cn
                        cur_edges: dict[str, dict[str, Any]] = {}
                        for raw_e in snap.get("edges", []):
                            ce = _canonical_edge(raw_e)
                            cur_edges[_edge_id(ce)] = ce

                        nodes_added: list[dict[str, Any]] = []
                        nodes_updated: list[dict[str, Any]] = []
                        node_sources: dict[str, dict[str, Any]] = {}
                        for nid in sorted(cur_nodes):
                            node_obj = cur_nodes[nid]
                            if nid not in prev_nodes:
                                nodes_added.append({**node_obj, "id": nid, "source_call": source_call})
                                node_sources[nid] = source_call
                            elif cur_nodes[nid] != prev_nodes[nid]:
                                nodes_updated.append({**node_obj, "id": nid, "source_call": source_call})

                        edges_added: list[dict[str, Any]] = []
                        edges_updated: list[dict[str, Any]] = []
                        edge_sources: dict[str, dict[str, Any]] = {}
                        for eid in sorted(cur_edges):
                            edge_obj = cur_edges[eid]
                            if eid not in prev_edges:
                                edges_added.append({**edge_obj, "id": eid, "source_call": source_call})
                                edge_sources[eid] = source_call
                            elif cur_edges[eid] != prev_edges[eid]:
                                edges_updated.append({**edge_obj, "id": eid, "source_call": source_call})

                        prev_nodes = cur_nodes
                        prev_edges = cur_edges

                        last_ans = snap.get("last_answer")
                        norm_ans = None
                        if isinstance(last_ans, dict):
                            ans_idx = len(replayed_answers) - 1
                            v_sha = (
                                recorded_digests[ans_idx]
                                if 0 <= ans_idx < len(recorded_digests)
                                else last_ans.get("path_subgraph_sha256")
                            )
                            v_file = (
                                recorded_answers[ans_idx].get("path_subgraph_file")
                                if 0 <= ans_idx < len(recorded_answers)
                                else last_ans.get("path_subgraph_file")
                            )
                            answered_iso = call_dt.isoformat().replace("+00:00", "Z")
                            det_answer_times.append(answered_iso)
                            raw_answered_at = last_ans.get("answered_at")
                            if isinstance(raw_answered_at, str):
                                answered_times[raw_answered_at] = answered_iso
                            norm_ans = _normalize_answer_for_export(
                                last_ans,
                                question=question,
                                started_iso=started_iso,
                                answered_iso=answered_iso,
                                verified_sha256=v_sha,
                                verified_file=v_file,
                            )

                        fix_scope = snap.get("fix_scope")
                        if isinstance(fix_scope, dict) and fix_scope.get("active"):
                            # Strip wall-clock expiry randomness for deterministic export
                            fix_scope = {
                                **fix_scope,
                                "scope_id": f"scope-{det_run_id[:12]}",
                                "frozen_at": call_dt.isoformat().replace("+00:00", "Z"),
                                "expires_at": (call_dt + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
                            }
                            if norm_ans and norm_ans.get("path_subgraph_sha256"):
                                fix_scope["path_sha256"] = norm_ans["path_subgraph_sha256"]

                        cur_join_stats = snap.get("join_stats") or {}
                        frame_obj: dict[str, Any] = {
                            "seq": seq,
                            "t": t_ms,
                            "duration_ms": duration_ms,
                            "tool": tool,
                            "arguments": _sanitize_call_arguments(arguments),
                            "is_error": replayed_is_error,
                            "call_id": call_id,
                            "nodes_added": nodes_added,
                            "nodes_updated": nodes_updated,
                            "edges_added": edges_added,
                            "edges_updated": edges_updated,
                            "node_sources": node_sources,
                            "edge_sources": edge_sources,
                            "node_count": len(cur_nodes),
                            "edge_count": len(cur_edges),
                        }
                        if cur_join_stats != prev_join_stats or idx == len(calls):
                            frame_obj["join_stats"] = cur_join_stats
                            prev_join_stats = cur_join_stats
                        if norm_ans != prev_answer or idx == len(calls):
                            frame_obj["last_answer"] = norm_ans
                            prev_answer = norm_ans
                        if fix_scope != prev_fix_scope or idx == len(calls):
                            frame_obj["fix_scope"] = fix_scope
                            prev_fix_scope = fix_scope
                        frames.append(frame_obj)

                if returned_log_lines:
                    scrubber = _PodLogScrubber(returned_log_lines)
                    for frame in frames:
                        frame["arguments"] = _scrub_log_excerpts_in_value(
                            frame["arguments"], scrubber
                        )

                # Named views over the final graph, computed here in Relate
                # so the static page can highlight them without a server.
                views_payload = compute_views(runtime.graph)

                # Read replayed final path_*.rl signature if one was produced
                replayed_final_rl_sig: dict[str, Any] | None = None
                if replayed_answers:
                    rep_last = replayed_answers[-1]
                    rep_fname = rep_last.get("path_subgraph_file")
                    if rep_fname and (runtime.ledger.directory / rep_fname).is_file():
                        replayed_final_rl_sig = _canonical_rl_path_signature(
                            runtime.ledger.directory / rep_fname
                        )

                # Connections projection for the scenario's own Incidents /
                # Connections tabs (tiles reflect this scenario's proxy_config).
                from .connections import ConnectionsAPI

                connections_projection = ConnectionsAPI(runtime=runtime).projection()
            finally:
                runtime.close()

            # Per-scenario saved runs, read from the replayed ledger after the
            # session closed (checked.json is written on close). Seeded past
            # runs (scenario 06) were copied into the same evidence root.
            from .incidents import list_incidents, read_incident

            incidents_list = list_incidents(ev_root)
            incident_details: dict[str, dict[str, Any]] = {}
            for run in incidents_list.get("incidents", []):
                try:
                    incident_details[run["run_id"]] = read_incident(ev_root, run["run_id"])
                except (FileNotFoundError, ValueError):
                    pass
            ended_dt = call_times[-1][1] if call_times else origin_dt
            static_tabs = _normalize_static_tabs(
                scenario_id,
                {
                    "connections_projection": connections_projection,
                    "incidents": incidents_list,
                    "incident_details": incident_details,
                    "started_iso": started_iso,
                    "ended_iso": ended_dt.isoformat().replace("+00:00", "Z"),
                    "det_answer_times": det_answer_times,
                    "answered_times": answered_times,
                    "action_check_times": action_check_times,
                    "scope_id": f"scope-{det_run_id[:12]}",
                    "recorded_answer_digests": recorded_digests,
                    "recorded_action_checks": _recorded_action_check_refs(evidence_dir),
                },
                det_run_id,
            )
            return (
                frames, type_labels, replayed_answers, replayed_final_rl_sig,
                views_payload, static_tabs,
            )

    (
        frames, type_labels, replayed_answers, replayed_final_rl_sig,
        views_payload, static_tabs,
    ) = asyncio.run(_run_replay())

    # 2. Cross-check replayed final answer against recorded answers.jsonl & path_*.rl
    replayed_final = replayed_answers[-1] if replayed_answers else None
    if recorded_final is not None:
        if replayed_final is None:
            raise DigestDriftError(
                f"{scenario_id}: recorded answers.jsonl has an answer, but replay produced none"
            )
        rec_sig = _answer_signature(recorded_final)
        rep_sig = _answer_signature(replayed_final)
        if rec_sig != rep_sig:
            raise DigestDriftError(
                f"{scenario_id}: replayed answer path drifted from recorded answers.jsonl: "
                f"recorded={rec_sig} replayed={rep_sig}"
            )
        rec_rl_sig = recorded_rl_sigs[-1] if recorded_rl_sigs else None
        if rec_rl_sig is not None and replayed_final_rl_sig != rec_rl_sig:
            raise DigestDriftError(
                f"{scenario_id}: replayed path subgraph drifted from recorded {recorded_final.get('path_subgraph_file')}"
            )

    verified_final_sha = recorded_digests[-1] if recorded_digests else None
    verified_final_file = (
        recorded_final.get("path_subgraph_file") if recorded_final is not None else None
    )

    # 3. Annotate the final frame with path keys, verified digest, and caveat wording
    if frames:
        final_frame = frames[-1]
        final_ans = final_frame.get("last_answer")
        if isinstance(final_ans, dict):
            path_keys = [f"{n['type']}:{n['key']}" for n in (final_ans.get("nodes") or [])]
            ans_kind = (
                "found"
                if final_ans.get("found")
                else "partial"
                if final_ans.get("partial")
                else "no_path"
            )
            if verified_final_sha is not None:
                final_ans["path_subgraph_sha256"] = verified_final_sha
            if verified_final_file is not None:
                final_ans["path_subgraph_file"] = verified_final_file
        else:
            path_keys = []
            ans_kind = "no_answer"

        # Final digest equality guard required by spec
        expected_recorded_sha = (
            recorded_final.get("path_subgraph_sha256") if recorded_final is not None else None
        )
        if verified_final_sha != expected_recorded_sha:
            raise DigestDriftError(
                f"{scenario_id}: final frame digest {verified_final_sha} != recorded {expected_recorded_sha}"
            )

        final_frame["is_final"] = True
        final_frame["path_keys"] = path_keys
        final_frame["path_subgraph_sha256"] = verified_final_sha
        final_frame["path_subgraph_file"] = verified_final_file
        final_frame["answer_kind"] = ans_kind
        final_frame["caveat"] = CAVEAT_TEXT if ans_kind != "no_answer" else None
        if ans_kind == "no_answer":
            final_frame["answer_label"] = NO_ANSWER_LABEL

    answer_md_path = scen_path / "answer.md"
    answer_md = (
        sanitize_export_text(answer_md_path.read_text(encoding="utf-8")).strip()
        if answer_md_path.is_file()
        else ""
    )

    # Build a bounded allowlist of verified identifiers from the frozen ledger
    # and exported graph so structured recorded_outcome endpoints (such as
    # Alert:CheckoutHigh5xx/shop/checkout-7f9c) survive free-text entropy redaction.
    verified_ids: set[str] = set()
    for ans in recorded_answers:
        for ep_key in ("start", "end"):
            ep = ans.get(ep_key)
            if isinstance(ep, dict):
                t, k = ep.get("type"), ep.get("key")
                if isinstance(t, str) and isinstance(k, str):
                    verified_ids.add(f"{t}:{k}")
                    verified_ids.add(k)
                elif isinstance(t, str):
                    verified_ids.add(t)
        for node in ans.get("nodes") or []:
            if isinstance(node, dict) and isinstance(node.get("type"), str) and isinstance(node.get("key"), str):
                verified_ids.add(f"{node['type']}:{node['key']}")
                verified_ids.add(node["key"])
        for hop in ans.get("hops") or []:
            if isinstance(hop, dict):
                for side in ("from", "to"):
                    s = hop.get(side)
                    if isinstance(s, dict) and isinstance(s.get("type"), str) and isinstance(s.get("key"), str):
                        verified_ids.add(f"{s['type']}:{s['key']}")
                        verified_ids.add(s["key"])
    for frame in frames:
        for n in frame.get("nodes_added") or []:
            if isinstance(n, dict):
                if isinstance(n.get("id"), str):
                    verified_ids.add(n["id"])
                props = n.get("props")
                if isinstance(props, dict) and isinstance(props.get("key"), str):
                    verified_ids.add(props["key"])

    recorded_outcome = (
        _sanitize_value(raw_recorded_outcome, allow_ids=frozenset(verified_ids))
        if raw_recorded_outcome is not None
        else _derive_recorded_outcome(recorded_final)
    )

    total_duration_ms = frames[-1]["t"] if frames else 0
    last_node_count = frames[-1]["node_count"] if frames else 0
    last_edge_count = frames[-1]["edge_count"] if frames else 0
    final_answer_kind = frames[-1].get("answer_kind", "no_answer") if frames else "no_answer"

    return {
        "static": True,
        "schema_version": 1,
        "session_id": det_run_id,
        "id": scenario_id,
        "title": title,
        "question": question,
        "expected": expected,
        "intent": intent,
        "note": note,
        "recorded_outcome": recorded_outcome,
        "answer_unsupported_claims": answer_unsupported_claims,
        "kind": kind,
        "eval_id": eval_id,
        "model": model,
        "recorded_at": recorded_at,
        "caveat": CAVEAT_TEXT if final_answer_kind != "no_answer" else None,
        "type_labels": type_labels,
        "frame_count": len(frames),
        "total_duration_ms": total_duration_ms,
        "node_count": last_node_count,
        "edge_count": last_edge_count,
        "answer_kind": final_answer_kind,
        "path_subgraph_file": verified_final_file,
        "path_subgraph_sha256": verified_final_sha,
        "answer_md": answer_md,
        "views": views_payload,
        "frames": frames,
        "static_tabs": static_tabs,
    }
