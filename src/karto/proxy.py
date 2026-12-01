"""FastMCP proxy wiring and the call-capture middleware.

FastMCP exposes proxied tools as ``{server}_{tool}``. The middleware runs on
the proxy's server side, so it sees the exposed name, the arguments and the
result for calls to upstream servers, not only mounted servers.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import sys
import uuid

import yaml
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable, Iterable, Mapping
from time import perf_counter

from mcp.types import CallToolResult, TextContent

from fastmcp import FastMCP
from fastmcp.mcp_config import MCPConfig
from fastmcp.server import create_proxy
from fastmcp.server.providers.proxy import ProxyClient
from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from pydantic import ValidationError as PydanticValidationError

from .redact import (
    begin_pinned_call,
    end_pinned_call,
    redact_text,
    register_minted_id,
)
from .tool_routing import RegisterTools, ToolRouter, validate_upstream_names

# ponytail: one constant pair for pod log line bounds; no config knob unless needed.
POD_LOGS_DEFAULT_TAIL = 200
POD_LOGS_MAX_TAIL = 1000
# Same reviewed-read treatment for Grafana query_loki_logs (mcp-grafana v2.3.0).
LOKI_LOGS_DEFAULT_LIMIT = 200
LOKI_LOGS_MAX_LIMIT = 1000

_LOG_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})(?:\s|$)"
)

STUB_SERVERS: dict[str, str] = {
    "github": "karto.stubs.github",
    "kubernetes": "karto.stubs.kubernetes",
}


def stub_config(servers: Mapping[str, str] | None = None) -> dict[str, Any]:
    """A canonical MCPConfig pointing at the local stdio stubs."""
    servers = servers or STUB_SERVERS
    return {
        "mcpServers": {
            name: {"command": sys.executable, "args": ["-m", module]}
            for name, module in servers.items()
        }
    }


@dataclass(frozen=True)
class ToolCallRecord:
    call_id: str
    session_id: str
    server: str
    tool: str
    exposed_name: str
    arguments: dict[str, Any]
    result: Any
    called_at: datetime
    text: str | None = None
    gateway: str | None = None
    started_clock: float | None = None
    upstream_ms: float | None = None
    response_bytes: int | None = None
    upstream_error: bool = False
    upstream: str | None = None
    credentials: list[dict[str, str]] | None = None


def split_exposed_name(
    exposed_name: str, servers: Iterable[str]
) -> tuple[str, str]:
    """Split ``{server}_{tool}`` using the known upstream names, longest first."""
    for server in sorted(servers, key=len, reverse=True):
        prefix = f"{server}_"
        if exposed_name.startswith(prefix):
            return server, exposed_name[len(prefix) :]
    raise ValueError(f"tool {exposed_name!r} has no known server prefix")


def _extract_result(result: Any) -> Any:
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    texts: list[str] = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if text is not None:
            texts.append(text)
    if not texts:
        return None
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except (json.JSONDecodeError, RecursionError, MemoryError):
            return texts[0]
    return texts


def _extract_text(result: Any) -> str | None:
    """Join the raw text blocks, for tools that map the text envelope."""
    texts: list[str] = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if text is not None:
            texts.append(text)
    if not texts:
        return None
    return "\n".join(texts)


class _PodListFilter:
    """Publication boundary for the checker's Pod discovery read.

    The upstream response can contain unrelated workloads (an upstream that
    ignores ``labelSelector``, or rows sharing the template hash). Only Pods
    whose ReplicaSet owner derives this exact Deployment — the same rule as
    ``action_targets.py`` — may reach the public graph, viewer samples and
    ``recent_results``. The checker itself still sees the full response; the
    record keeps its call ID, arguments and timing either way.
    """

    def __init__(self, namespace: str, deployment_name: str, path_pods: set[str]) -> None:
        self.namespace = namespace
        self.deployment_name = deployment_name
        self.path_pods = set(path_pods)

    def keep(self, pod: Any) -> bool:
        from .action_check import _pod_deployment

        if not isinstance(pod, dict) or _pod_deployment(pod) != (
            self.namespace, self.deployment_name
        ):
            return False
        # The deleted path Pod is already public; republishing its (possibly
        # still-terminating) row would overwrite the investigation's record.
        # Only candidate replacement rows are published.
        return (pod.get("metadata") or {}).get("name") not in self.path_pods

    def __call__(self, record: ToolCallRecord) -> ToolCallRecord:
        if record.tool != "pods_list_in_namespace":
            return record
        text, kept = self._filter_text(record.text)
        return replace(
            record,
            result=self._filter_payload(record.result, kept),
            text=text,
        )

    @staticmethod
    def _rows(payload: Any) -> list | None:
        if isinstance(payload, list) and all(isinstance(p, dict) for p in payload):
            return payload
        if isinstance(payload, dict):
            items = payload.get("items")
            if isinstance(items, list) and all(isinstance(p, dict) for p in items):
                return items
        return None

    def _filter_payload(self, payload: Any, kept: list | None) -> Any:
        rows = self._rows(payload)
        if rows is None:
            if isinstance(payload, dict) and isinstance(payload.get("items"), list):
                # A compact table (kubernetes-mcp-server): rows carry Name and
                # Namespace only, so keep exactly the rows the full text kept.
                if kept is None:
                    return None
                names = {
                    (p["metadata"].get("namespace"), p["metadata"].get("name"))
                    for p in kept
                }
                out = dict(payload)
                out["items"] = [
                    row for row in payload["items"]
                    if isinstance(row, dict) and (row.get("Namespace"), row.get("Name")) in names
                ]
                return out
            # Not a decodable Pod list: nothing may be published from it.
            return None
        filtered = [p for p in rows if self.keep(p)]
        if isinstance(payload, dict):
            out = dict(payload)
            out["items"] = filtered
            return out
        return filtered

    def _filter_text(self, text: str | None) -> tuple[str | None, list | None]:
        if text is None:
            return None, None
        try:
            loaded = yaml.safe_load(text)
        except yaml.YAMLError:
            return None, None
        rows = self._rows(loaded)
        if rows is None:
            return None, None
        kept = [p for p in rows if self.keep(p)]
        return yaml.safe_dump(kept, sort_keys=False), kept


def _bound_log_arg(
    arguments: Mapping[str, Any] | None,
    arg: str,
    default: int,
    maximum: int,
) -> tuple[int, str | None, dict[str, Any]]:
    """Enforce the proxy line bounds on a pods_log ``tail`` or Loki ``limit``."""
    args = dict(arguments or {})
    raw = args.get(arg)
    if raw is None or (isinstance(raw, int) and not isinstance(raw, bool) and raw <= 0):
        effective = default
        note: str | None = (
            f"karto: {arg} defaulted to {default} lines (max {maximum})"
        )
    elif isinstance(raw, bool) or not isinstance(raw, int):
        raise ToolError(f"{arg} must be an integer")
    elif raw > maximum:
        effective = maximum
        note = f"karto: {arg} capped at {maximum} lines"
    else:
        effective = raw
        note = None
    args[arg] = effective
    return effective, note, args


def _log_time_range(lines: Iterable[str]) -> tuple[str | None, str | None]:
    """Source time range from RFC3339/ISO-8601 prefixes on log lines, if any."""
    moments: list[datetime] = []
    for line in lines:
        match = _LOG_TS_RE.match(line)
        if match is None:
            continue
        base, frac, tz = match.groups()
        offset = "+00:00" if tz == "Z" else (f"{tz[:3]}:{tz[3:]}" if len(tz) == 5 else tz)
        iso = base.replace(" ", "T") + (f".{frac[:6]}" if frac else "") + offset
        try:
            moments.append(datetime.fromisoformat(iso).astimezone(UTC))
        except ValueError:
            continue
    if not moments:
        return None, None
    return (
        min(moments).strftime("%Y-%m-%dT%H:%M:%SZ"),
        max(moments).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _sanitize_pod_log_result(
    result: Any,
    args: Mapping[str, Any],
    effective_tail: int,
    tail_note: str | None,
) -> tuple[ToolResult, dict[str, Any] | None]:
    """Fail-closed redaction, line cap and metadata extraction for pods_log.

    Log text returned to the agent passes through ``redact_text`` (registered
    secrets, explicit credential patterns and high-entropy tokens). Only
    metadata is returned for the graph and ledger; log text is never kept.
    v0.1.3 pods_log is plain text: upstream structuredContent and meta are
    dropped, so no second channel can bypass the cap or the redactor (a
    structured dict key is never scrubbed for credential patterns). The same
    bounds apply to error text.
    """
    is_error = bool(getattr(result, "is_error", False))
    raw_text = _extract_text(result) or ""

    lines = raw_text.splitlines()
    if len(lines) > effective_tail:
        capped_text = "\n".join(lines[-effective_tail:])
        if raw_text.endswith("\n"):
            capped_text += "\n"
        trunc = f"output truncated to last {effective_tail} lines"
        tail_note = (
            f"{tail_note}; {trunc}"
            if tail_note
            else f"karto: {trunc} (max {POD_LOGS_MAX_TAIL})"
        )
    else:
        capped_text = raw_text

    redacted_body = redact_text(capped_text)
    if tail_note:
        visible_text = f"[{tail_note}]\n{redacted_body}" if redacted_body else f"[{tail_note}]"
    else:
        visible_text = redacted_body
    if is_error:
        return (
            ToolResult(
                content=[TextContent(type="text", text=visible_text)],
                is_error=True,
            ),
            None,
        )
    redacted_lines = redacted_body.splitlines()
    first_ts, last_ts = _log_time_range(redacted_lines)

    log_meta: dict[str, Any] = {
        "pod": redact_text(str(args.get("name", ""))),
        "previous": bool(args.get("previous", False)),
        "line_count": len(redacted_lines),
        "byte_count": len(redacted_body.encode("utf-8")),
    }
    namespace = args.get("namespace")
    if isinstance(namespace, str) and namespace.strip():
        log_meta["namespace"] = redact_text(namespace.strip())
    container = args.get("container")
    if isinstance(container, str) and container.strip():
        log_meta["container"] = redact_text(container.strip())
    if first_ts is not None:
        log_meta["first_timestamp"] = first_ts
    if last_ts is not None:
        log_meta["last_timestamp"] = last_ts

    return (
        ToolResult(
            content=[TextContent(type="text", text=visible_text)],
            is_error=False,
        ),
        log_meta,
    )


# Metric aggregations/functions, recognized only at the head of the query
# (outside any {...}); "rate(" inside a line filter never matches.
_METRIC_HEAD_RE = re.compile(
    r"(?:count_over_time|bytes_over_time|bytes_rate|rate_counter|rate|"
    r"sum_over_time|avg_over_time|min_over_time|max_over_time|"
    r"quantile_over_time|stddev_over_time|stdvar_over_time|"
    r"first_over_time|last_over_time|absent_over_time|"
    r"sum|avg|min|max|topk|bottomk|stddev|stdvar|count|sort|sort_desc)\s*\("
)


def _is_metric_logql(logql: Any) -> bool:
    return isinstance(logql, str) and _METRIC_HEAD_RE.match(logql.strip()) is not None


def _bound_loki_log_args(
    arguments: Mapping[str, Any] | None,
) -> tuple[int, str | None, dict[str, Any]]:
    """Bound query_loki_logs ``limit`` like pods_log ``tail``. The caller's
    limit is always validated and capped, metric queries included (metric
    samples get the same entry cap as log lines). format is pinned to
    "full": the compact/loki formats have no top-level data list, which
    would defeat the reviewed log shape."""
    args = dict(arguments or {})
    if str(args.get("format") or "").lower() not in ("", "full"):
        raise ToolError('format must be "full" (the proxy only bounds the full log format)')
    args["format"] = "full"
    return _bound_log_arg(args, "limit", LOKI_LOGS_DEFAULT_LIMIT, LOKI_LOGS_MAX_LIMIT)


def _norm_log_timestamp(value: Any) -> str | None:
    """RFC3339 timestamps become UTC RFC3339 (second precision); Unix
    nanosecond numbers are converted; anything else is dropped."""
    if isinstance(value, str):
        match = _LOG_TS_RE.match(value.strip())
        if match is None:
            return None
        base, frac, tz = match.groups()
        offset = "+00:00" if tz == "Z" else (f"{tz[:3]}:{tz[3:]}" if len(tz) == 5 else tz)
        try:
            moment = datetime.fromisoformat(base.replace(" ", "T") + offset)
        except ValueError:
            return None
    elif isinstance(value, int) and not isinstance(value, bool):
        try:
            moment = datetime.fromtimestamp(value / 1e9, UTC)
        except (ValueError, OverflowError, OSError):
            return None
    else:
        return None
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# Fallback/error text byte bound: at most one average log line per allowed
# entry, so a single huge line (a compact payload) cannot pass uncapped.
LOKI_TEXT_MAX_BYTES = LOKI_LOGS_MAX_LIMIT * 1024


def _cap_text_lines(
    raw_text: str, effective_limit: int, limit_note: str | None
) -> tuple[str, str | None]:
    """Cap fallback/error text by line count AND byte size; the visible text
    is always bounded, whatever shape the upstream returned."""
    lines = raw_text.splitlines()
    if len(lines) > effective_limit:
        raw_text = "\n".join(lines[-effective_limit:])
        trunc = f"output truncated to last {effective_limit} lines"
        limit_note = (
            f"{limit_note}; {trunc}" if limit_note
            else f"karto: {trunc} (max {LOKI_LOGS_MAX_LIMIT})"
        )
    if len(raw_text.encode("utf-8")) > LOKI_TEXT_MAX_BYTES:
        raw_text = raw_text.encode("utf-8")[-LOKI_TEXT_MAX_BYTES:].decode("utf-8", "ignore")
        trunc = "output truncated by size"
        limit_note = f"{limit_note}; {trunc}" if limit_note else f"karto: {trunc}"
    return raw_text, limit_note


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value == value
        and value not in (float("inf"), float("-inf"))
    )


def _validated_samples(entries: list) -> list[dict[str, Any]]:
    """Metric samples keep only a validated numeric shape: RFC3339/Unix-ns
    timestamp, finite numeric value, or [unix seconds, numeric string]
    pairs. Anything else (free text, embedded tokens) is dropped."""
    def _numeric_string(text: Any) -> bool:
        if not isinstance(text, str):
            return False
        try:
            return _is_finite_number(float(text))
        except ValueError:
            return False

    samples: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        sample: dict[str, Any] = {}
        ts = _norm_log_timestamp(entry.get("timestamp"))
        if ts is not None:
            sample["timestamp"] = ts
        if _is_finite_number(entry.get("value")):
            sample["value"] = entry["value"]
        values = entry.get("values")
        if isinstance(values, list):
            # Keep only validated pairs; a free-text reading (an embedded
            # token) is dropped, never copied.
            valid = [
                pair for pair in values
                if isinstance(pair, list) and len(pair) == 2
                and _is_finite_number(pair[0]) and _numeric_string(pair[1])
            ]
            if valid:
                sample["values"] = valid
        if sample:
            samples.append(sample)
    return samples


def _sanitize_loki_log_result(
    result: Any,
    args: Mapping[str, Any],
    effective_limit: int,
    limit_note: str | None,
) -> tuple[ToolResult, dict[str, Any] | None]:
    """The pods_log treatment for query_loki_logs (mcp-grafana v2.3.0).

    The result is one JSON text payload ({data: [{timestamp, line, labels}],
    metadata, hints}). Every log line is capped and passed through
    ``redact_text``; labels, structured metadata, parsed labels and hints are
    dropped, so no second field or channel can carry unbounded or unredacted
    log text (a dict key is never scrubbed for credential patterns). Only
    metadata (query hash, counts, time range, call id added by the recorder)
    reaches the mapper and ledger. The same bounds apply to error text.
    """
    is_error = bool(getattr(result, "is_error", False))
    raw_text = _extract_text(result) or ""
    if is_error:
        raw_text, limit_note = _cap_text_lines(raw_text, effective_limit, limit_note)
        visible = redact_text(raw_text)
        if limit_note:
            visible = f"[{limit_note}]\n{visible}" if visible else f"[{limit_note}]"
        return (
            ToolResult(content=[TextContent(type="text", text=visible)], is_error=True),
            None,
        )
    try:
        payload = json.loads(raw_text)
    except (json.JSONDecodeError, RecursionError, MemoryError):
        payload = None
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        # Not the reviewed log shape (malformed JSON or a compact payload):
        # one bounded (lines AND bytes), redacted text channel, no evidence.
        raw_text, limit_note = _cap_text_lines(raw_text, effective_limit, limit_note)
        visible = redact_text(raw_text)
        if limit_note:
            visible = f"[{limit_note}]\n{visible}" if visible else f"[{limit_note}]"
        return (
            ToolResult(content=[TextContent(type="text", text=visible)], is_error=False),
            None,
        )
    log_entries = [
        entry for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("line"), str)
    ]
    if entries and not log_entries:
        # A metric result (samples with value/values, no log lines): keep only
        # the validated numeric shape, capped like log entries; labels/hints
        # are dropped like log labels, and no evidence record is kept.
        samples = _validated_samples(entries)
        if len(samples) > effective_limit:
            samples = samples[:effective_limit]
            trunc = f"output truncated to {effective_limit} samples"
            limit_note = (
                f"{limit_note}; {trunc}" if limit_note
                else f"karto: {trunc} (max {LOKI_LOGS_MAX_LIMIT})"
            )
        text = json.dumps({"data": samples}, ensure_ascii=False)
        if limit_note:
            text = f"[{limit_note}]\n{text}"
        return (
            ToolResult(content=[TextContent(type="text", text=text)], is_error=False),
            None,
        )
    kept: list[dict[str, Any]] = []
    for entry in log_entries:
        item = {"line": redact_text(entry["line"])}
        # Timestamps are validated (RFC3339 or Unix ns -> UTC RFC3339);
        # anything else is dropped, never copied verbatim.
        ts = _norm_log_timestamp(entry.get("timestamp"))
        if ts is not None:
            item["timestamp"] = ts
        kept.append(item)
    if len(kept) > effective_limit:
        # Upstream default direction is backward (newest first): keep the head.
        direction = str(args.get("direction") or "backward").lower()
        kept = kept[:effective_limit] if direction != "forward" else kept[-effective_limit:]
        trunc = f"output truncated to {effective_limit} lines"
        limit_note = (
            f"{limit_note}; {trunc}"
            if limit_note
            else f"karto: {trunc} (max {LOKI_LOGS_MAX_LIMIT})"
        )
    body = "\n".join(item["line"] for item in kept)
    out: dict[str, Any] = {"data": kept}
    meta = payload.get("metadata")
    if isinstance(meta, dict):
        # Only the bounded numeric counts; never upstream free text.
        out["metadata"] = {
            name: meta[name]
            for name in ("maxLinesAllowed", "resultsTruncated")
            if isinstance(meta.get(name), (int, bool))
        }
        out["metadata"]["linesReturned"] = len(kept)
    text = json.dumps(out, ensure_ascii=False)
    if limit_note:
        text = f"[{limit_note}]\n{text}"
    logql = args.get("logql")
    log_meta: dict[str, Any] = {
        "query_sha256": hashlib.sha256(
            (logql if isinstance(logql, str) else "").encode("utf-8")
        ).hexdigest(),
        "line_count": len(kept),
        "byte_count": len(body.encode("utf-8")),
    }
    for name in ("startRfc3339", "endRfc3339"):
        value = args.get(name)
        if isinstance(value, str) and value.strip():
            log_meta[name] = redact_text(value.strip())
    # Exact namespace/pod equality labels of a simple stream selector, for the
    # LOGS_OF join; anything the conservative matcher cannot prove binds nothing.
    from .fix_scope import _loki_selector_labels

    selector = _loki_selector_labels(args.get("logql"))
    if selector:
        for name in ("namespace", "pod"):
            if selector.get(name):
                log_meta[name] = redact_text(selector[name])
    # Only validated UTC RFC3339 timestamps reach log_meta (and LokiLog);
    # there is no raw min/max fallback.
    timestamps = sorted(item["timestamp"] for item in kept if "timestamp" in item)
    first_ts, last_ts = (timestamps[0], timestamps[-1]) if timestamps else (None, None)
    if first_ts is not None:
        log_meta["first_timestamp"] = first_ts
    if last_ts is not None:
        log_meta["last_timestamp"] = last_ts
    return (
        ToolResult(content=[TextContent(type="text", text=text)], is_error=False),
        log_meta,
    )


def _sanitize_loki_patterns_result(
    result: Any,
    effective_limit: int,
    limit_note: str | None,
) -> ToolResult:
    """query_loki_patterns returns log-derived pattern strings (with <_>
    placeholders), so they get the same bounded, redacted, text-only
    treatment; no evidence record is kept for them."""
    is_error = bool(getattr(result, "is_error", False))
    raw_text = _extract_text(result) or ""
    try:
        payload = json.loads(raw_text)
    except (json.JSONDecodeError, RecursionError, MemoryError):
        payload = None
    if isinstance(payload, list):
        kept = [
            {
                "pattern": redact_text(item["pattern"]),
                # totalCount must be a non-bool int; anything else is dropped.
                **(
                    {"totalCount": item["totalCount"]}
                    if isinstance(item.get("totalCount"), int)
                    and not isinstance(item.get("totalCount"), bool)
                    else {}
                ),
            }
            for item in payload
            if isinstance(item, dict) and isinstance(item.get("pattern"), str)
        ]
        if len(kept) > effective_limit:
            kept = kept[:effective_limit]
            trunc = f"output truncated to {effective_limit} patterns"
            limit_note = f"{limit_note}; {trunc}" if limit_note else f"karto: {trunc}"
        text = json.dumps(kept, ensure_ascii=False)
    else:
        raw_text, limit_note = _cap_text_lines(raw_text, effective_limit, limit_note)
        text = redact_text(raw_text)
    if limit_note:
        text = f"[{limit_note}]\n{text}" if text else f"[{limit_note}]"
    return ToolResult(content=[TextContent(type="text", text=text)], is_error=is_error)


class CallRecorder(Middleware):
    """Records configured upstream tool calls, including their visible result.

    Local proxy tools such as ``graph_path`` are addressed without an upstream
    prefix and are skipped. Capture is fail-open: an extraction or record
    failure never blocks or alters the result the agent receives.
    ``pods_log`` and Grafana ``query_loki_logs`` are the explicit exceptions:
    their line count is bounded and their text is redacted fail-closed on
    every returned channel (upstream structuredContent/meta are dropped)
    before returning to the agent, and only metadata (never log text) is
    passed to the mapper and ledger.
    """

    def __init__(
        self,
        servers: Iterable[str],
        *,
        processor: Callable[[ToolCallRecord], None] | None = None,
        on_recorded: Callable[[ToolCallRecord], Awaitable[None]] | None = None,
        fingerprint_headers: Callable[[str, Mapping[str, str]], list[dict[str, str]]] | None = None,
        retain_results: bool = True,
        history_limit: int | None = None,
        local_tools: Iterable[str] = (),
        router: ToolRouter | None = None,
        pod_log_servers: Iterable[str] = ("kubernetes",),
        loki_log_servers: Iterable[str] = ("grafana",),
    ) -> None:
        self.router = router or ToolRouter(())
        self.servers = tuple(servers)
        self.local_tools = frozenset(local_tools)
        self.pod_log_servers = frozenset(pod_log_servers)
        self.loki_log_servers = frozenset(loki_log_servers)
        self.processor = processor
        self.on_recorded = on_recorded
        self.fingerprint_headers = fingerprint_headers
        self._credentials: ContextVar[dict | None] = ContextVar("call_credentials", default=None)
        self._captured_calls: ContextVar[list[ToolCallRecord] | None] = ContextVar(
            "captured_calls", default=None
        )
        self._row_filter: ContextVar[Callable[[ToolCallRecord], ToolCallRecord] | None] = ContextVar(
            "record_row_filter", default=None
        )
        self.retain_results = retain_results
        self.history_limit = history_limit
        self.calls: list[ToolCallRecord] = []
        self.server: Any = None

    def http_client_factory(self, upstream: str) -> Callable:
        from mcp.shared._httpx_utils import create_mcp_http_client

        async def capture(request: Any) -> None:
            credentials = self.fingerprint_headers(upstream, request.headers)
            state = self._credentials.get()
            if state is not None and request.method == "POST":
                message = json.loads(request.content)
                if message.get("method") == "tools/call":
                    state[upstream] = credentials

        def factory(**kwargs: Any) -> Any:
            # Keep the SDK's within-origin redirect policy, including on retries.
            kwargs.pop("follow_redirects", None)
            client = create_mcp_http_client(**kwargs)
            client.event_hooks.setdefault("request", []).append(capture)
            return client

        return factory

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        token = self._credentials.set({})
        pin_token = begin_pinned_call()
        try:
            return await self._call_tool(context, call_next)
        finally:
            end_pinned_call(pin_token)
            self._credentials.reset(token)

    async def _call_tool(self, context: Any, call_next: Any) -> Any:
        started_at = datetime.now(UTC)
        started_clock = perf_counter()
        name = context.message.name
        if (
            name not in self.local_tools
            and name not in self.router.tools
            and self.server is not None
        ):
            try:
                await self.server.list_tools(run_middleware=False)
            except Exception:
                pass
        entry = self.router.tools.get(name)
        is_pod_log = (
            entry is not None
            and entry.server in self.pod_log_servers
            and entry.tool == "pods_log"
        )
        is_loki_log = (
            entry is not None
            and entry.server in self.loki_log_servers
            and entry.tool == "query_loki_logs"
        )
        is_loki_patterns = (
            entry is not None
            and entry.server in self.loki_log_servers
            and entry.tool == "query_loki_patterns"
        )
        effective_tail = POD_LOGS_DEFAULT_TAIL
        tail_note: str | None = None
        bounded_args: dict[str, Any] = {}
        if is_pod_log:
            effective_tail, tail_note, bounded_args = _bound_log_arg(
                context.message.arguments, "tail", POD_LOGS_DEFAULT_TAIL, POD_LOGS_MAX_TAIL
            )
            context.message.arguments = bounded_args
        elif is_loki_log:
            effective_tail, tail_note, bounded_args = _bound_loki_log_args(
                context.message.arguments
            )
            context.message.arguments = bounded_args
        elif is_loki_patterns:
            effective_tail = LOKI_LOGS_MAX_LIMIT
            bounded_args = dict(context.message.arguments or {})
        try:
            result = await call_next(context)
        except (Exception, asyncio.CancelledError) as exc:
            upstream_ms = (perf_counter() - started_clock) * 1000
            try:
                await self._capture(
                    context, None, started_at, started_clock, upstream_ms,
                    upstream_error=True, is_pod_log=is_pod_log or is_loki_log or is_loki_patterns,
                )
            except Exception:
                pass
            if (is_pod_log or is_loki_log or is_loki_patterns) and isinstance(exc, ToolError):
                raise ToolError(redact_text(str(exc))) from None
            raise
        upstream_ms = (perf_counter() - started_clock) * 1000
        log_meta: dict[str, Any] | None = None
        if is_pod_log or is_loki_log or is_loki_patterns:
            # Fail-closed: redaction and line capping run outside the fail-open
            # capture block so raw log text can never return to the agent.
            if is_loki_patterns:
                result = _sanitize_loki_patterns_result(result, effective_tail, tail_note)
            else:
                sanitize = _sanitize_pod_log_result if is_pod_log else _sanitize_loki_log_result
                result, log_meta = sanitize(
                    result, bounded_args, effective_tail, tail_note
                )
        try:
            if (name not in self.local_tools
                    and name not in self.router.tools and self.server is not None):
                await self.server.list_tools(run_middleware=False)
            await self._capture(
                context, result, started_at, started_clock, upstream_ms,
                is_pod_log=is_pod_log or is_loki_log or is_loki_patterns, log_meta=log_meta,
            )
        except Exception:
            pass
        return result

    async def _capture(
        self, context: Any, result: Any, started_at: datetime | None = None,
        started_clock: float | None = None, upstream_ms: float | None = None,
        upstream_error: bool = False,
        *,
        is_pod_log: bool = False,
        log_meta: dict[str, Any] | None = None,
    ) -> None:
        params = context.message
        name = params.name
        # Local graph tools are never upstream calls, even when a single
        # upstream leaves every tool (local included) without a prefix.
        if name in self.local_tools:
            return
        entry = self.router.tools.get(name)
        if entry is None or entry.server is None:
            return
        fastmcp_context = context.fastmcp_context
        session_id = (
            fastmcp_context.session_id if fastmcp_context is not None else "unknown"
        )
        response_bytes = None
        if started_clock is not None and hasattr(result, "to_mcp_result"):
            wire = result.to_mcp_result()
            if isinstance(wire, tuple):
                wire = CallToolResult(content=wire[0], structuredContent=wire[1])
            elif isinstance(wire, list):
                wire = CallToolResult(content=wire)
            response_bytes = len(wire.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8"))
        call_id = register_minted_id(uuid.uuid4().hex)
        if is_pod_log:
            # Metadata only for log reads (pods_log, query_loki_logs): log text
            # never enters ToolCallRecord, recent_results, the graph or the ledger.
            record_result: Any = {**log_meta, "call_id": call_id} if log_meta is not None else None
            record_text: str | None = None
        else:
            record_result = _extract_result(result)
            record_text = _extract_text(result)
        record = ToolCallRecord(
            call_id=call_id,
            session_id=session_id,
            server=entry.server,
            tool=entry.tool,
            exposed_name=params.name,
            arguments=dict(params.arguments or {}),
            result=record_result,
            called_at=started_at or datetime.now(UTC),
            text=record_text,
            gateway=entry.gateway,
            started_clock=started_clock,
            upstream_ms=upstream_ms,
            response_bytes=response_bytes,
            upstream_error=upstream_error or bool(getattr(result, "is_error", False)),
            upstream=entry.upstream,
            credentials=(self._credentials.get() or {}).get(
                entry.upstream, [{"kind": "none", "fingerprint": "none"}]
            ) if self.fingerprint_headers is not None else None,
        )
        # The runtime keeps only minimal metadata: no arguments or results, so
        # unredacted upstream output is never retained, and bounds the history
        # so it cannot grow without limit. Spike tests keep the full diagnostic
        # history. The processor always sees the full transient record.
        if self.retain_results:
            self.calls.append(record)
        else:
            self.calls.append(
                replace(record, arguments={}, result=None, text=None)
            )
        if self.history_limit is not None and len(self.calls) > self.history_limit:
            del self.calls[: len(self.calls) - self.history_limit]
        captured = self._captured_calls.get()
        if captured is not None:
            captured.append(record)
        published = record
        row_filter = self._row_filter.get()
        if row_filter is not None:
            # The checker's discovery read: unrelated rows never reach the
            # graph, samples or recent_results. A filter failure publishes
            # nothing rather than everything.
            try:
                published = row_filter(record)
            except Exception:
                published = replace(record, result=None, text=None)
        try:
            # Every completed call reaches the processor (accounting included);
            # _process skips domain mapping for error results.
            if self.processor is not None:
                self.processor(published)
        finally:
            if self.on_recorded is not None:
                await self.on_recorded(record)

    def session_ids(self) -> set[str]:
        return {call.session_id for call in self.calls}

    def calls_for(self, session_id: str) -> list[ToolCallRecord]:
        return [call for call in self.calls if call.session_id == session_id]

    @contextlib.contextmanager
    def capture_calls(self):
        """Capture upstream ``ToolCallRecord`` entries recorded in this task."""
        bucket: list[ToolCallRecord] = []
        token = self._captured_calls.set(bucket)
        try:
            yield bucket
        finally:
            self._captured_calls.reset(token)

    @contextlib.contextmanager
    def filter_rows(self, row_filter: Callable[[ToolCallRecord], ToolCallRecord] | None):
        """Narrow what one read publishes to the processor (graph, samples).

        Held by ``action_check`` around its Pod discovery read. The captured
        record and the checker's own result stay complete; only publication
        is filtered."""
        token = self._row_filter.set(row_filter)
        try:
            yield
        finally:
            self._row_filter.reset(token)


class LocalToolArgs(Middleware):
    """A fixed message for invalid arguments to the proxy's own tools.

    FastMCP's argument validation error quotes every rejected input value
    (and unexpected keys), which may hold secrets. For the tools named here
    it is replaced with one fixed message per tool; valid input still goes
    through FastMCP's own validation unchanged.
    """

    def __init__(self, messages: Mapping[str, str]) -> None:
        self.messages = dict(messages)

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        message = self.messages.get(context.message.name)
        if message is None:
            return await call_next(context)
        try:
            return await call_next(context)
        except (ValidationError, PydanticValidationError):
            raise ToolError(message) from None


def build_proxy(
    config: Mapping[str, Any] | None = None,
    recorder: CallRecorder | None = None,
    lifespan: Any = None,
    guard: Middleware | None = None,
    namespaced: Iterable[str] = (),
) -> Any:
    settings: dict[str, Any] = {} if lifespan is None else {"lifespan": lifespan}
    config = dict(config) if config is not None else stub_config()
    servers = dict(config.get("mcpServers") or {})
    # One proxy per upstream, mounted under its name: FastMCP's multi-server
    # composite fails as a whole when one URL upstream is unreachable, which
    # would hide every other upstream's tools. Mounted separately, a dead
    # server hides only its own. A single direct upstream keeps unprefixed
    # names, as before. With none (all switched off on the Connections page)
    # the proxy serves graph_path alone.
    proxy = FastMCP("karto", **settings)
    # Stdio transports keep their subprocess alive between calls; they are
    # kept here so a session reset (Apply) can stop the old subprocesses.
    proxy.stdio_transports = []
    validate_upstream_names(servers)
    router = guard.router if guard is not None else recorder.router if recorder is not None else ToolRouter(())
    if recorder is not None:
        recorder.router = router
        recorder.server = proxy
    for name, entry in servers.items():
        target: Any = {"mcpServers": {name: entry}}
        if "command" in entry:
            target = MCPConfig.from_dict(target).mcpServers[name].to_transport()
            proxy.stdio_transports.append(target)
        elif recorder is not None and recorder.fingerprint_headers is not None:
            target = MCPConfig.from_dict(target).mcpServers[name].to_transport()
            target.httpx_client_factory = recorder.http_client_factory(name)
        namespace = name if len(servers) > 1 or name in namespaced else None
        # The agent's own HTTP headers (Authorization included) stop here: an
        # upstream sees only the headers its config names.
        upstream = create_proxy(
            ProxyClient(target, mode="auto", forward_incoming_headers=False)
        )
        # Register before namespacing; the exposed name cannot prove ownership.
        upstream.add_transform(RegisterTools(router, name, namespace))
        proxy.mount(upstream, namespace=namespace)
    if guard is not None:
        proxy.add_middleware(guard)
    if recorder is not None:
        proxy.add_middleware(recorder)
    return proxy
