"""Redaction for upstream results before the mapper sees them.

The agent still receives the original tool result. This module produces a
separate, redacted copy for the graph. Secret-looking fields and values are
removed; join keys (commit SHAs, image digests, UUIDs) are deliberately kept.

Known credentials are removed exactly, whatever they look like. Configured
credentials (proxy.yaml ``${VAR}`` values, Connections page secrets, legacy
store rows) are registered permanently when their headers are built.
Credentials seen on forwarded calls rotate, so they are registered in
append-only chunked regex buckets: every value seen keeps being scrubbed
(nothing is ever evicted), earlier buckets are never rebuilt, and each
in-flight call additionally pins its own credential forms in a ContextVar
until the call finishes. Registered values are scrubbed from every redacted
string (graph, snapshot, ledger, question) and from every log record,
including formatted tracebacks raised inside the MCP SDK.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import re
import threading
from collections import Counter
from collections.abc import Collection, Iterable
from contextvars import ContextVar, Token
from typing import Any
from urllib.parse import quote, quote_plus

# "auth" only as a whole word part, so author and authored_at survive.
SECRET_FIELD_RE = re.compile(
    r"key|token|passw|pwd|secret|credential|authorization|(?:^|[_-])auth(?:$|[_-])",
    re.IGNORECASE,
)

_GH_TOKEN_RE = re.compile(
    r"\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"
)
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_JWT_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b"
)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"[\s\S]*?"
    r"(?:-----END [A-Z ]*PRIVATE KEY-----|$)"
)
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")

_VALUE_PATTERNS = (_GH_TOKEN_RE, _AWS_KEY_RE, _JWT_RE, _PEM_RE, _BEARER_RE)

_SHA40_RE = re.compile(r"[0-9a-fA-F]{40}")
_VSHA_RE = re.compile(r"[vV][0-9a-fA-F]{40}")
_DIGEST_RE = re.compile(r"(?:sha256:)?[0-9a-fA-F]{64}")
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_HEX32_RE = re.compile(r"[0-9a-fA-F]{32}")
_TOKEN_CHARS_RE = re.compile(r"[A-Za-z0-9+/=_-]+")
TOKEN_CANDIDATE_RE = re.compile(r"[A-Za-z0-9+/=_-]{32,}")
_SNAKE_WORDS_RE = re.compile(r"[a-z]+(?:_[a-z]+)+")
_VOWELS = frozenset("aeiouy")
_CONSONANT_RUN_RE = re.compile(r"[^aeiouy]{6}")
_PROMETHEUS_METRIC_SUFFIXES = (
    "_total",
    "_bytes",
    "_seconds",
    "_count",
    "_sum",
    "_bucket",
    "_ratio",
    "_info",
    "_created",
)
_FILE_EXT_RE = re.compile(r"\.[a-z][a-z0-9]{0,9}(?![A-Za-z0-9+/=_-])")
# The two container series the grafana mapping reviews
# (mappings/grafana.yaml): their names survive redaction in the Prometheus
# ``__name__`` label only, never as an ordinary value.
REVIEWED_METRIC_NAMES = frozenset({
    "container_memory_working_set_bytes",
    "container_cpu_usage_seconds_total",
})

# The owner/branch path of a standard merge first line is public repo structure
# the mapper needs to recognise the merge convention; the entropy heuristic
# must not erase it. Explicit credential patterns still apply to the token.
_MERGE_LINE_RE = re.compile(r"^(Merge pull request #\d+ from )([^/\s]+/\S+)$")

REDACTED = "[REDACTED]"

# Every credential (proxy.yaml ${VAR} values, page tokens, legacy store rows)
# must be at least this long; a shorter one is refused before it is forwarded
# (config._resolve_headers), because scrubbing a 1-7 character string exactly
# would also erase ordinary text.
MIN_CREDENTIAL = 8
MIN_KNOWN_SECRET = MIN_CREDENTIAL
_MAX_MINTED_IDS = 4096
# Forwarded-call credentials rotate without bound. They are kept forever in
# immutable chunked buckets: a bucket is compiled once when full and never
# rebuilt, so registration cost stays flat while no seen value is ever lost.
_FORWARDED_CHUNK = 64
_known_lock = threading.Lock()
_known: set[str] = set()
_known_re: re.Pattern[str] | None = None
_forwarded_seen: set[str] = set()
_forwarded_buckets: list[re.Pattern[str]] = []
_forwarded_open: list[str] = []
_forwarded_open_count = 0
_forwarded_open_re: re.Pattern[str] | None = None
# Patterns pinned by the in-flight call (CallRecorder.on_call_tool), so a
# call's own credential is scrubbed until its processing finishes.
_pinned_call_patterns: ContextVar[list[re.Pattern[str]] | None] = ContextVar(
    "redact_pinned_call_patterns", default=None
)
_minted_ids: dict[str, None] = {}
_previous_factory: Any = None


def _variants(value: str) -> set[str]:
    """The literal value plus the reversible forms real transports emit:
    JSON/repr escaping, URL encoding (percent and plus) and base64 (standard
    and URL-safe, padded and unpadded). A credential split across fragments,
    embedded inside a larger encoded blob or transformed otherwise is outside
    exact matching."""
    raw = value.encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    url64 = base64.urlsafe_b64encode(raw).decode("ascii")
    return {
        value,
        json.dumps(value)[1:-1],
        repr(value)[1:-1],
        quote(value, safe=""),
        quote(value),
        quote_plus(value),
        b64,
        b64.rstrip("="),
        url64,
        url64.rstrip("="),
    }


def _compile_variants(variants: Iterable[str]) -> re.Pattern[str]:
    ordered = sorted(set(variants), key=len, reverse=True)
    return re.compile("|".join(re.escape(item) for item in ordered))


def register_secret(value: str) -> None:
    """Remember a configured credential so it is scrubbed from graph and logs.
    Permanent: for the bounded set built at startup (proxy.yaml, page, store).
    Rotating forwarded-call credentials use register_forwarded_secret."""
    value = value.strip()
    if len(value) < MIN_KNOWN_SECRET:
        return
    variants = _variants(value)
    global _known_re
    with _known_lock:
        if variants <= _known:
            return
        _known.update(variants)
        _known_re = _compile_variants(_known)
    install_log_scrubber()


def register_forwarded_secret(value: str | Iterable[str]) -> None:
    """Remember a credential seen on a forwarded call (all its forms together
    as one unit). Append-only: variants collect into an open chunk compiled
    into an immutable bucket once full; nothing is evicted and no earlier
    bucket is rebuilt, so rotation cost stays flat and every value seen keeps
    being scrubbed exactly."""
    forms = (value,) if isinstance(value, str) else tuple(value)
    global _forwarded_open, _forwarded_open_count, _forwarded_open_re
    with _known_lock:
        variants: set[str] = set()
        for form in forms:
            form = form.strip()
            if len(form) < MIN_KNOWN_SECRET or form in _known or form in _forwarded_seen:
                continue
            _forwarded_seen.add(form)
            variants.update(_variants(form))
        if not variants:
            return
        _forwarded_open.extend(variants)
        _forwarded_open_count += 1
        _forwarded_open_re = None
        if _forwarded_open_count >= _FORWARDED_CHUNK:
            _forwarded_buckets.append(_compile_variants(_forwarded_open))
            _forwarded_open = []
            _forwarded_open_count = 0
    install_log_scrubber()


def begin_pinned_call() -> Token:
    """Start pinning credentials for one in-flight call; pair with
    end_pinned_call so the call's own forms are scrubbed until it finishes."""
    return _pinned_call_patterns.set([])


def end_pinned_call(token: Token) -> None:
    _pinned_call_patterns.reset(token)


def pin_credential_forms(forms: Iterable[str]) -> None:
    pinned = _pinned_call_patterns.get()
    if pinned is None:
        return
    variants: set[str] = set()
    for form in forms:
        form = form.strip()
        if len(form) >= MIN_KNOWN_SECRET:
            variants.update(_variants(form))
    if variants:
        pinned.append(_compile_variants(variants))


def register_minted_id(value: str) -> str:
    """Exempt exact proxy-minted IDs from entropy checks, not credential scrubbing."""
    if isinstance(value, str) and _HEX32_RE.fullmatch(value):
        with _known_lock:
            _minted_ids[value] = None
            if len(_minted_ids) > _MAX_MINTED_IDS:
                _minted_ids.pop(next(iter(_minted_ids)))
    return value


def _is_minted_id(value: str, allowed_ids: Collection[str] = ()) -> bool:
    if _HEX32_RE.fullmatch(value) is None:
        return False
    if value in allowed_ids:
        return True
    with _known_lock:
        return value in _minted_ids


def _scrub_longest_first(patterns: list[re.Pattern[str]], text: str) -> str:
    spans = []
    for pattern in patterns:
        spans.extend(match.span() for match in pattern.finditer(text))
    if not spans:
        return text
    # Leftmost-longest across every bucket: a registered superstring is
    # redacted whole, never as a shorter prefix plus a leaked suffix.
    spans.sort(key=lambda span: (span[0], -span[1]))
    pieces = []
    pos = 0
    for start, end in spans:
        if start < pos:
            continue
        pieces.append(text[pos:start])
        pieces.append(REDACTED)
        pos = end
    pieces.append(text[pos:])
    return "".join(pieces)


def scrub_known(text: str) -> str:
    global _forwarded_open_re
    with _known_lock:
        patterns = list(_forwarded_buckets)
        if _forwarded_open:
            if _forwarded_open_re is None:
                _forwarded_open_re = _compile_variants(_forwarded_open)
            patterns.append(_forwarded_open_re)
        if _known_re is not None:
            patterns.append(_known_re)
    pinned = _pinned_call_patterns.get()
    if pinned:
        patterns.extend(pinned)
    if not patterns:
        return text
    return _scrub_longest_first(patterns, text)


# pydantic validation errors echo the rejected input ("input_value=..."),
# which for an upstream response is raw upstream data. It is never logged.
_INPUT_VALUE_RE = re.compile(r"input_value=.*?, input_type=", re.DOTALL)
# Loggers that parse upstream responses: their tracebacks are reduced to the
# exception classes, never the upstream text they quote.
_UPSTREAM_LOGGERS = ("mcp.", "httpx", "httpcore")


def _clean(text: str) -> str:
    return scrub_known(_INPUT_VALUE_RE.sub("input_value=[withheld], input_type=", text))


def _exception_classes(exc: BaseException | None) -> str:
    names = []
    while exc is not None and len(names) < 10:
        names.append(type(exc).__name__)
        exc = exc.__cause__ or exc.__context__
    return " <- ".join(names) + " (upstream diagnostic withheld)"


def _scrubbing_record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
    record = _previous_factory(*args, **kwargs)
    try:
        message = record.getMessage()
        clean = _clean(message)
        if clean != message:
            record.msg, record.args = clean, None
        if record.exc_info:
            # Format the traceback now and drop the live exception, so no
            # handler can re-render raw text later.
            if record.name.startswith(_UPSTREAM_LOGGERS):
                record.exc_text = _exception_classes(record.exc_info[1])
            else:
                text = logging.Formatter().formatException(record.exc_info)
                record.exc_text = _clean(text)
            record.exc_info = None
        if record.stack_info:
            record.stack_info = _clean(record.stack_info)
    except Exception:
        record.msg, record.args, record.exc_info = "log record withheld", None, None
    return record


def install_log_scrubber() -> None:
    """Install the scrubbing log-record factory once; called at startup."""
    global _previous_factory
    with _known_lock:
        if _previous_factory is not None:
            return
        _previous_factory = logging.getLogRecordFactory()
        logging.setLogRecordFactory(_scrubbing_record_factory)


def _is_secret_field(name: str) -> bool:
    return bool(SECRET_FIELD_RE.search(name))


# A bounded Kubernetes object name (DNS-1123 subdomain charset and length).
_K8S_NAME_RE = re.compile(r"[a-z0-9](?:[-a-z0-9.]*[a-z0-9])?")
_K8S_LABEL_RE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")


def _is_secret_reference(name: str, item: Any) -> bool:
    """``secretName`` is the Kubernetes convention for a secret *reference*: a
    bounded object name, never a credential value. Exactly that field keeps its
    value only when the value is exactly that shape; credential-pattern,
    entropy and known-secret scrubbing still apply to it like to any other
    value."""
    return (
        name.lower() == "secretname"
        and isinstance(item, str)
        and 0 < len(item) <= 253
        and _K8S_NAME_RE.fullmatch(item) is not None
    )


def _is_reviewed_metric_name(name: Any, item: Any) -> bool:
    return name == "__name__" and isinstance(item, str) and item in REVIEWED_METRIC_NAMES


def _is_join_key(value: str) -> bool:
    return bool(
        _SHA40_RE.fullmatch(value)
        or _VSHA_RE.fullmatch(value)
        or _DIGEST_RE.fullmatch(value)
        or _UUID_RE.fullmatch(value)
    )


def _valid_name_segments(part: str) -> bool:
    return all(
        len(segment) <= (20 if segment.isalpha() else 10)
        for segment in re.split(r"[-.]", part)
    )


def _is_k8s_object_name(value: str) -> bool:
    """A DNS-1123 subdomain, optionally prefixed ``<namespace>/``, with the
    separators and short segments real generated names have: at most 10
    characters for a segment containing a digit (pod-template hashes, pod
    suffixes, job timestamps), at most 20 for an all-letter segment."""
    if "/" in value:
        namespace, _, name = value.partition("/")
        if _K8S_LABEL_RE.fullmatch(namespace) is None:
            return False
        parts = (namespace, name)
    else:
        name = value
        parts = (name,)
    return (
        0 < len(name) <= 253
        and _K8S_NAME_RE.fullmatch(name) is not None
        and ("-" in value or "." in value)
        and all(_valid_name_segments(part) for part in parts)
    )


def _is_prometheus_metric_name(value: str) -> bool:
    """Recognize reviewed metrics or bounded letter words with a metric suffix."""
    if value in REVIEWED_METRIC_NAMES:
        return True
    if (
        len(value) > 253
        or not value.endswith(_PROMETHEUS_METRIC_SUFFIXES)
        or _SNAKE_WORDS_RE.fullmatch(value) is None
    ):
        return False
    parts = value.split("_")
    return (
        len(parts) >= 2
        and any(len(part) >= 3 for part in parts)
        and sum(1 for part in parts if any(ch in _VOWELS for ch in part)) * 2 >= len(parts)
        and all(
            len(part) <= 20 and _CONSONANT_RUN_RE.search(part) is None
            for part in parts
        )
    )


def _is_path_like(value: str, *, has_extension: bool = False) -> bool:
    """A relative slash-separated path whose segments each pass the existing
    name rules (DNS-1123 label/name bounds and segment-length limits), with an
    optional single trailing slash for directory paths."""
    if "/" not in value or len(value) > 253:
        return False
    trailing = value.endswith("/")
    trimmed = value[:-1] if trailing else value
    if not trimmed or trimmed.startswith("/") or trimmed.endswith("/") or "//" in trimmed:
        return False
    parts = trimmed.split("/")
    if len(parts) < 2:
        return False
    has_separator = has_extension or "-" in trimmed or "." in trimmed
    if not has_separator:
        return False
    for index, part in enumerate(parts):
        pattern = _K8S_NAME_RE if index == len(parts) - 1 else _K8S_LABEL_RE
        if not (0 < len(part) <= 253) or pattern.fullmatch(part) is None:
            return False
        if not _valid_name_segments(part):
            return False
    return True


def _high_entropy(value: str) -> bool:
    if len(value) < 32 or not _TOKEN_CHARS_RE.fullmatch(value):
        return False
    # Kubernetes object names and relative repo paths are public structure;
    # exempt from the entropy heuristic only. Ceiling: a credential shaped
    # exactly like a DNS name or path passes here (all-letter segments <= 20
    # chars, segments containing a digit <= 10); only the explicit credential
    # patterns and registered known secrets catch it.
    if _is_k8s_object_name(value) or _is_path_like(value):
        return False
    if not any(ch.isalpha() for ch in value):
        return False
    counts = Counter(value)
    length = len(value)
    entropy = -sum(
        (count / length) * math.log2(count / length) for count in counts.values()
    )
    return entropy >= 3.5


def _looks_like_secret(value: str, *, allow_entropy: bool = False) -> bool:
    if any(pattern.search(value) for pattern in _VALUE_PATTERNS):
        return True
    stripped = value.strip()
    if _is_join_key(stripped) or _is_minted_id(stripped):
        return False
    # ``allow_entropy`` exempts the reviewed metric names (and only those)
    # from the entropy heuristic; credential patterns above always win.
    return False if allow_entropy else _high_entropy(stripped)


def _redact_tokens(text: str, *, allowed_ids: Collection[str] = ()) -> str:
    allowed = frozenset(
        item for item in allowed_ids if isinstance(item, str) and _HEX32_RE.fullmatch(item)
    )

    def replace(match: re.Match[str]) -> str:
        candidate = match.group(0)
        if _is_join_key(candidate) or _is_minted_id(candidate, allowed):
            return candidate
        if _is_prometheus_metric_name(candidate):
            return candidate
        has_ext = _FILE_EXT_RE.match(text, match.end()) is not None
        if _is_path_like(candidate, has_extension=has_ext):
            return candidate
        return REDACTED if _high_entropy(candidate) else candidate

    return TOKEN_CANDIDATE_RE.sub(replace, text)


def redact_text(text: str, *, allowed_ids: Collection[str] = ()) -> str:
    """Redact secret-looking substrings from free text, such as a question."""
    text = scrub_known(text)
    for pattern in _VALUE_PATTERNS:
        text = pattern.sub(REDACTED, text)
    first, newline, rest = text.partition("\n")
    merge = _MERGE_LINE_RE.match(first)
    if merge is not None:
        return merge.group(1) + merge.group(2) + newline + _redact_tokens(
            rest, allowed_ids=allowed_ids
        )
    return _redact_tokens(text, allowed_ids=allowed_ids)


def redact(value: Any) -> Any:
    """Return a redacted copy. Secret-looking dict fields are dropped."""
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for name, item in value.items():
            if isinstance(name, str) and _is_secret_field(name) and not _is_secret_reference(name, item):
                continue
            keep_metric = isinstance(name, str) and _is_reviewed_metric_name(name, item)
            if isinstance(item, str) and _looks_like_secret(item, allow_entropy=keep_metric):
                continue
            if isinstance(name, str):
                name = scrub_known(name)
            # Exact known-secret scrubbing runs first and wins over every
            # exemption: the preserved metric name is scrubbed, and the
            # redaction marker in it then blocks the metric at the mapper's
            # key check, as it does for other key fields.
            cleaned[name] = scrub_known(item) if keep_metric else redact(item)
        return cleaned
    if isinstance(value, list):
        cleaned_items = []
        for item in value:
            if isinstance(item, str) and _looks_like_secret(item):
                cleaned_items.append(REDACTED)
            else:
                cleaned_items.append(redact(item))
        return cleaned_items
    if isinstance(value, str):
        return redact_text(value)
    return value
