"""Stage 2: the ``fix_scope`` local tool and the fix-phase read restriction.

``fix_scope`` freezes a proposal scope from the ledger's in-memory last answer
record, and only if that record found a path and no newer answer exists. It
copies the record's path file into a private temporary directory, checks the
copy's SHA-256 against the record and the file name against the session
directory, and reads the copy's nodes back through ``relate.connect(path,
read_only=True)``. The scope holds a scope ID, a generation, the run ID, the
repository, the path's nodes with their roles, the reads allowed during the
fix with exact targets, and an expiry 30 minutes out. A failed check freezes
nothing and ``fix_scope`` says why, with one fixed refusal per reason.

While a scope is active, the guard refuses every call that is not one of the
allowed reads (reason ``outside_fix_scope``). The two workload-bound discovery
reads a Deployment restart target needs belong to ``action_check`` alone,
inside a scope-bound admission it holds itself (``checker_reads``); an agent
can never list the namespace. A call to the configured repository's
server must name that repository (``outside_repository``). The
scope ends at ``new_session`` or Apply, at a new ``answer_path`` record, at
its expiry, or with the process; reads are unrestricted again after that and
writes stay denied. Refusals are recorded as in stage 1, with the new reason
classes. Nothing here ever writes upstream: the fix is a proposal for a
person.
"""

from __future__ import annotations

import re
import shutil
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

import relate
from fastmcp.exceptions import ToolError

from .action_targets import ACTION_TARGETS_NOTE, derive

# ponytail: reuse the ledger's own digest code, so the freeze check can never
# hash differently from the writer.
from .ledger import _sha256
from .policy import OUTSIDE_FIX_SCOPE, OUTSIDE_REPOSITORY
from .proxy import _extract_result
from .redact import register_minted_id

# A repository-qualified node key (config-lineage design): the argument value
# is the part after the separator ("owner/repo@sha" -> "sha").
def _short_key(key: str) -> str:
    return key.rsplit("@", 1)[-1].rsplit("#", 1)[-1]

FIX_SCOPE_TTL = 30 * 60.0  # the scope expires 30 minutes after it is frozen

# Fixed refusals from ``fix_scope`` itself. One fixed message per reason;
# they never echo the arguments.
NO_ANSWER = "no_answer"
PARTIAL_ANSWER = "partial_answer"
NO_REPOSITORY = "no_repository"
MULTI_REPO = "multi_repo"
DIGEST_MISMATCH = "digest_mismatch"
PATH_MISSING = "path_missing"
STALE_SCOPE = "stale_scope"

FIX_SCOPE_REFUSALS = {
    NO_ANSWER: (
        "fix_scope refused (no_answer): this session has no found answer path "
        "to fix; no scope was frozen."
    ),
    PARTIAL_ANSWER: (
        "fix_scope refused (partial_answer): the last answer is a partial "
        "path, not a found path; fix_scope needs a found path, so no scope was "
        "frozen."
    ),
    NO_REPOSITORY: (
        "fix_scope refused (no_repository): no app repository is configured "
        "for this proxy, so there is nothing a proposal could target; no scope "
        "was frozen."
    ),
    MULTI_REPO: (
        "fix_scope refused (multi_repo): the answer path does not prove the "
        "configured app repository and nothing outside the configured "
        "repositories; no scope was frozen."
    ),
    DIGEST_MISMATCH: (
        "fix_scope refused (digest_mismatch): the path file does not match "
        "the digest recorded for it; no scope was frozen."
    ),
    PATH_MISSING: (
        "fix_scope refused (path_missing): the path file is missing from the "
        "session directory; no scope was frozen."
    ),
    STALE_SCOPE: (
        "fix_scope refused (stale_scope): that scope ID and generation are not "
        "the active scope; no scope was frozen."
    ),
}

FIX_SCOPE_ARGS_ERROR = (
    "fix_scope takes no arguments to freeze a scope for the last found answer, "
    "or scope_id (a string) and generation (an integer) together to re-check "
    "an existing scope"
)

PROPOSAL_INSTRUCTION = (
    "Re-check live state with only the reads above (exact targets). Then "
    "answer with a proposal for a person: what to revert or change and why (a "
    "path shows a link, not a proven cause), the evidence digest and scope ID, "
    "the exact commands (for example git revert <sha>, or git revert -m 1 "
    "<sha> for a merge commit), the risks, and what to verify. If a simple "
    "revert will not do (for example the files changed after the merge), say "
    "so and propose the alternative. Say plainly that nothing was written and "
    "that the proxy is read-only."
)

FIX_SCOPE_DESCRIPTION = (
    "Freeze the fix scope for the LAST found answer path, when the user asks "
    "to fix what the answer linked (a partial path is not enough and is "
    "refused). Returns the path's nodes with their roles, "
    "the only reads allowed while the scope is active (exact targets; "
    "everything else is refused), that writes are denied, and how to write the "
    "proposal. Takes no arguments. Pass scope_id and generation together to "
    "re-check an existing scope; a stale pair is refused. The scope ends at "
    "new_session, Apply, a new graph_path answer, or 30 minutes."
)

# The node role in the fix, by node type. Freight, Stage and Application are
# GitOps evidence: context only, never a fix candidate (decisions.md #23).
# A mapping-declared type (anything outside this table) is context only too
# (decisions.md #26) until a later decision says otherwise.
ROLES = {
    "PullRequest": "pull_request",
    "Commit": "commit",
    "ImageTag": "image",
    "Pod": "pod",
    "Alert": "alert",
    "Event": "context",
    "Freight": "context",
    "Stage": "context",
    "Application": "context",
    "Flow": "context",
    "Policy": "context",
}

# The pull request's own reads. Only these methods: details, commits, files
# and diff; comments, reviews and statuses are not part of the dependency set.
PR_METHODS = {"get", "get_commits", "get_files", "get_diff"}

# Unlike query-addressed searches, these v2.1.0 handlers use owner/repo as targets.
REPOSITORY_TOOLS = frozenset({
    "pull_request_read", "get_commit", "get_file_contents",
    "list_commits", "list_pull_requests",
})
READ_ARGUMENTS = {
    "pull_request_read": frozenset({"method", "owner", "repo", "pullNumber", "page", "perPage"}),
    "get_commit": frozenset({"owner", "repo", "sha", "detail", "page", "perPage"}),
    "get_file_contents": frozenset({"owner", "repo", "path", "ref", "sha", "fields"}),
    "pods_get": frozenset({"name", "namespace"}),
    "pods_list_in_namespace": frozenset({"namespace"}),
    "events_list": frozenset({"namespace"}),
    "pods_log": frozenset({"name", "namespace", "container", "previous", "tail"}),
    "query_loki_logs": frozenset({
        "datasourceUid", "logql", "startRfc3339", "endRfc3339", "limit",
        "direction", "queryType", "stepSeconds",
    }),
    "alerting_rules_read": frozenset({"operation", "rule_uid", "limit_alerts"}),
}

# Argument names the checker-private discovery reads may use. They are never
# public scope reads (an agent must not be able to list unrelated workloads),
# so these entries are matched only while ``action_check`` holds a live
# admission, and only with bound selectors: Pod discovery carries
# ``labelSelector`` for the frozen pod-template-hash (a Pod-delete restart
# recreates the Pod from the same ReplicaSet template, so the hash does not
# roll), and Events carry ``fieldSelector`` for the one replacement Pod the
# checker discovered.
CHECKER_ARGUMENTS = {
    "pods_list_in_namespace": frozenset({"namespace", "labelSelector"}),
    "events_list": frozenset({"namespace", "fieldSelector"}),
}

# Set by ``FixScopeManager.checker_reads`` around one upstream read: the
# ``(scope_id, generation)`` the checker is bound to. A context variable, so it
# is invisible to callers and cannot be claimed by a tool argument.
_CHECKER_READS: ContextVar[tuple[str, int] | None] = ContextVar("karto_checker_reads", default=None)


# Conservative LogQL stream-selector matcher for the fix scope: only plain
# equality matchers on identifier labels with double-quoted values (no
# regex/negative matchers, backticks or escapes), and the selector must bind
# both namespace and pod exactly. Anything else is refused under fix_scope.
_LOKI_SELECTOR_RE = re.compile(r"\{([^{}]*)\}")
_LOKI_MATCHER_RE = re.compile(r'\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"([^"\\]*)"\s*(?:,|$)')


def _loki_selector_labels(logql: Any) -> dict[str, str] | None:
    """Exact equality labels of a simple ``{a="b", ...}`` stream selector, or
    None when the query is anything the conservative matcher cannot prove."""
    if not isinstance(logql, str):
        return None
    match = _LOKI_SELECTOR_RE.match(logql.strip())
    if match is None:
        return None
    body = match.group(1)
    labels: dict[str, str] = {}
    pos = 0
    while body[pos:].strip():
        m = _LOKI_MATCHER_RE.match(body, pos)
        if m is None or m.group(1) in labels:
            return None
        labels[m.group(1)] = m.group(2)
        pos = m.end()
    if not labels:
        return None
    return labels


# After the leading stream selector, only these stages are safe under a fix
# scope: line filters and parser stages, then label filters. No second
# selector, binary operator (or/and/unless/+...), label_format/line_format,
# unwrap or metric range can match, so they are refused. Quoted filter
# text is matched whole, so `{...} |= "rate("` is a safe line filter.
_LOKI_QUOTED = r'(?:"(?:[^"\\]|\\.)*"|`[^`]*`)'
_LOKI_SAFE_TAIL_RE = re.compile(
    rf'(?:\|~|\|=|!=|!~)\s*{_LOKI_QUOTED}'          # line filter
    rf'|\|\s*(?:json|logfmt|unpack)(?:\s+{_LOKI_QUOTED})?'  # parser stage
    rf'|\|\s*(?:pattern|regexp)\s+{_LOKI_QUOTED}'
    rf'|(?:==|!=|>=|<=|=~|!~|>|<|=)\s*(?:{_LOKI_QUOTED}|\d+(?:\.\d+)?(?:ns|us|ms|s|m|h)?)'
    rf'|\|'                                          # bare pipe (drop stage)
    rf'|[A-Za-z_][A-Za-z0-9_]*'
    rf'|\d+(?:\.\d+)?(?:ns|us|ms|s|m|h)?'
)
# Stages/operators that rewrite labels or join other streams: never safe,
# even though their names alone would tokenize as identifiers.
_LOKI_UNSAFE_WORDS = frozenset({
    "label_format", "line_format", "unwrap", "or", "and", "unless", "bool",
    "on", "ignoring", "group_left", "group_right", "by", "without",
})


def _loki_tail_is_safe(logql: Any) -> bool:
    """True when everything after the leading {...} selector is empty or
    safe line-filter/parser/label-filter stages (fix_scope)."""
    if not isinstance(logql, str):
        return False
    text = logql.strip()
    match = _LOKI_SELECTOR_RE.match(text)
    if match is None:
        return False
    rest = text[match.end():]
    pos = 0
    while pos < len(rest):
        if rest[pos].isspace():
            pos += 1
            continue
        token = _LOKI_SAFE_TAIL_RE.match(rest, pos)
        if token is None or token.group() in _LOKI_UNSAFE_WORDS:
            return False
        pos = token.end()
    return True


# Conservative LogQL stream-selector matcher for the fix scope: only plain
# equality matchers on identifier labels with double-quoted values (no
# regex/negative matchers, backticks or escapes), and the selector must bind
# both namespace and pod exactly. Anything else is refused under fix_scope.
_LOKI_SELECTOR_RE = re.compile(r"\{([^{}]*)\}")
_LOKI_MATCHER_RE = re.compile(r'\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"([^"\\]*)"\s*(?:,|$)')


def _loki_selector_labels(logql: Any) -> dict[str, str] | None:
    """Exact equality labels of a simple ``{a="b", ...}`` stream selector, or
    None when the query is anything the conservative matcher cannot prove."""
    if not isinstance(logql, str):
        return None
    match = _LOKI_SELECTOR_RE.match(logql.strip())
    if match is None:
        return None
    body = match.group(1)
    labels: dict[str, str] = {}
    pos = 0
    while body[pos:].strip():
        m = _LOKI_MATCHER_RE.match(body, pos)
        if m is None or m.group(1) in labels:
            return None
        labels[m.group(1)] = m.group(2)
        pos = m.end()
    if not labels:
        return None
    return labels


# After the leading stream selector, only these stages are safe under a fix
# scope: line filters and parser stages, then label filters. No second
# selector, binary operator (or/and/unless/+...), label_format/line_format,
# unwrap or metric range can match, so they are refused. Quoted filter
# text is matched whole, so `{...} |= "rate("` is a safe line filter.
_LOKI_QUOTED = r'(?:"(?:[^"\\]|\\.)*"|`[^`]*`)'
_LOKI_SAFE_TAIL_RE = re.compile(
    rf'(?:\|~|\|=|!=|!~)\s*{_LOKI_QUOTED}'          # line filter
    rf'|\|\s*(?:json|logfmt|unpack)(?:\s+{_LOKI_QUOTED})?'  # parser stage
    rf'|\|\s*(?:pattern|regexp)\s+{_LOKI_QUOTED}'
    rf'|(?:==|!=|>=|<=|=~|!~|>|<|=)\s*(?:{_LOKI_QUOTED}|\d+(?:\.\d+)?(?:ns|us|ms|s|m|h)?)'
    rf'|\|'                                          # bare pipe (drop stage)
    rf'|[A-Za-z_][A-Za-z0-9_]*'
    rf'|\d+(?:\.\d+)?(?:ns|us|ms|s|m|h)?'
)
# Stages/operators that rewrite labels or join other streams: never safe,
# even though their names alone would tokenize as identifiers.
_LOKI_UNSAFE_WORDS = frozenset({
    "label_format", "line_format", "unwrap", "or", "and", "unless", "bool",
    "on", "ignoring", "group_left", "group_right", "by", "without",
})


def _loki_tail_is_safe(logql: Any) -> bool:
    """True when everything after the leading {...} selector is empty or
    safe line-filter/parser/label-filter stages (fix_scope)."""
    if not isinstance(logql, str):
        return False
    text = logql.strip()
    match = _LOKI_SELECTOR_RE.match(text)
    if match is None:
        return False
    rest = text[match.end():]
    pos = 0
    while pos < len(rest):
        if rest[pos].isspace():
            pos += 1
            continue
        token = _LOKI_SAFE_TAIL_RE.match(rest, pos)
        if token is None or token.group() in _LOKI_UNSAFE_WORDS:
            return False
        pos = token.end()
    return True


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _epoch_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _norm(name: str, value: Any) -> str:
    """Target comparison: owner and repo are case-insensitive, nothing else."""
    text = "" if value is None else str(value)
    return text.lower() if name in ("owner", "repo") else text


def _matches(
    tool: str,
    call_args: dict[str, Any],
    allowed: dict[str, set[str]],
    arg_names: frozenset[str],
) -> bool:
    if set(call_args) - arg_names:
        return False
    if tool == "get_file_contents":
        if call_args.get("sha"):
            if "sha" not in allowed:
                return False
        elif "sha" in allowed:
            return False
    for name, values in allowed.items():
        if name == "logql":
            logql = call_args.get("logql")
            labels = _loki_selector_labels(logql)
            if (
                labels is None
                or not _loki_tail_is_safe(logql)
                or any(
                    labels.get(label) not in wanted for label, wanted in values.items()
                )
            ):
                return False
            continue
        if name not in call_args or _norm(name, call_args[name]) not in values:
            return False
    return True


class _Refusal(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class FixScope:
    """One frozen proposal scope. ``allowed`` entries are ``{server, tool,
    args}`` where each arg maps to the set of accepted values (owner and repo
    pre-lowercased). The learned sets are shared with the entries, so a target
    learned from an allowed read (the PR's files, the commits it lists) is
    matched exactly from then on.

    ``checker_allowed`` entries are the same shape but are never part of the
    scope's advertised reads: ``check_read`` matches them only while
    ``action_check`` holds a live admission for this scope and generation.
    ``checker_pod_selectors`` holds the frozen ``pod-template-hash``
    ``labelSelector`` per restart target; ``checker_event_selectors`` is the
    set the checker fills with the ``fieldSelector`` of the one replacement
    Pod it discovered, so its Event read is bound to that Pod rather than to
    the whole namespace.
    """

    scope_id: str
    generation: int
    run_id: str
    repository: str
    path_file: str
    path_sha256: str
    nodes: list[dict[str, Any]]
    allowed: list[dict[str, Any]]
    action_targets: list[dict[str, Any]] = field(default_factory=list)
    checker_allowed: list[dict[str, Any]] = field(default_factory=list)
    checker_pod_selectors: set[str] = field(default_factory=set)
    checker_event_selectors: set[str] = field(default_factory=set)
    files: set[str] = field(default_factory=set)
    extra_commits: set[str] = field(default_factory=set)
    question: str = ""
    created_at: str = ""
    expires_at: float = 0.0
    ended: str | None = None
    workdir: str | None = None


def _read_nodes(copy: Path) -> list[dict[str, Any]]:
    """The path's domain nodes (no ToolCall, no LedgerMeta) with their stored
    properties, read from the digest-checked copy opened read-only."""
    db = relate.connect(str(copy), read_only=True)
    try:
        rows = db.execute(
            "MATCH (n) RETURN labels(n)[0] AS label, properties(n) AS props"
        ).fetchall()
    finally:
        db.close()
    nodes = []
    for row in rows:
        if row["label"] in ("ToolCall", "LedgerMeta"):
            continue
        props = dict(row["props"])
        key = props.pop("key", "")
        nodes.append({"type": row["label"], "key": key, "props": props})
    return nodes


def _learn_files(scope: FixScope, payload: Any) -> None:
    items = payload.get("files") if isinstance(payload, dict) else payload
    for item in items or []:
        if isinstance(item, dict) and isinstance(item.get("filename"), str):
            scope.files.add(item["filename"])


def _learn_commits(scope: FixScope, payload: Any) -> None:
    items = payload if isinstance(payload, list) else [payload]
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("sha"), str):
            scope.extra_commits.add(item["sha"])


class FixScopeManager:
    """Freezes and enforces the fix scope; one per proxy runtime.

    ``repositories`` maps ``owner/name`` to its role ("app" or "config");
    ``self.repository`` is the app repository a proposal targets. The
    repository's server is the mapping's producer of ``PullRequest`` records.
    Without an app repository ``fix_scope`` freezes nothing (spec: "Without
    the setting, fix_scope returns no scope"). Config-repository nodes in a
    path freeze as context-only: no read and no proposal targets them in v1.
    """

    def __init__(
        self,
        *,
        mapper: Any,
        ledger: Any,
        run_id: str,
        repositories: Mapping[str, str] | None = None,
        ttl: float = FIX_SCOPE_TTL,
    ) -> None:
        self.mapper = mapper
        self.ledger = ledger
        self.run_id = run_id
        self.ttl = ttl
        self.repositories: dict[str, str] = {
            name.lower(): role for name, role in (repositories or {}).items()
        }
        self.repository = next(
            (name for name, role in self.repositories.items() if role == "app"), None
        )
        self.repo_server = (
            mapper.mappings.producers.get("PullRequest") if self.repositories else None
        )
        # The Loki datasources seen on successful query_loki_logs calls this
        # session: the fix scope binds a Loki read to one of them, never to
        # another cluster/env's same-named pods (multi-cluster boundary).
        self.loki_datasources: set[str] = set()
        self._scope: FixScope | None = None
        self._generation = 0

    # -- the guard's hooks ------------------------------------------------

    def check_read(self, server: str | None, tool: str | None, args: dict) -> str | None:
        """None to pass the call; otherwise the fixed reason class to refuse.

        While a scope is live everything outside its exact dependency set is
        refused as ``outside_fix_scope`` (reads and writes alike). With no
        scope, the repository pin applies from startup: a call to the
        repository's server must name a configured repository (app or config).
        Resources and prompts (``tool is None``) are never in a scope's
        dependency set.

        A read carrying a checker admission never falls back to unrestricted
        investigation reads: if its scope ended or expired mid-check, it is
        refused, so the checker fails closed instead of reading unscoped.
        """
        self._sweep()
        scope = self._scope
        if scope is not None:
            if tool is not None and any(
                entry["server"] == server
                and entry["tool"] == tool
                and _matches(tool, args, entry["args"], READ_ARGUMENTS.get(tool, frozenset()))
                for entry in scope.allowed
            ):
                return None
            if self._checker_matches(scope, server, tool, args):
                return None
            return OUTSIDE_FIX_SCOPE
        if _CHECKER_READS.get() is not None:
            return OUTSIDE_FIX_SCOPE
        if self.repositories and server == self.repo_server:
            if tool not in REPOSITORY_TOOLS or not self._proves_repository(args):
                return OUTSIDE_REPOSITORY
        return None

    def _checker_matches(
        self, scope: FixScope, server: str | None, tool: str | None, args: dict
    ) -> bool:
        """True only for this live scope's checker-private discovery reads."""
        bound = _CHECKER_READS.get()
        if bound is None or bound != (scope.scope_id, scope.generation) or scope.ended is not None:
            return False
        return tool is not None and any(
            entry["server"] == server
            and entry["tool"] == tool
            and _matches(tool, args, entry["args"], CHECKER_ARGUMENTS.get(tool, frozenset()))
            for entry in scope.checker_allowed
        )

    @contextmanager
    def checker_reads(self, scope: FixScope) -> Iterator[None]:
        """Admission for the checker-private discovery reads of one scope.

        Held by ``action_check`` around each of its own upstream reads. It is a
        context variable, so an ordinary caller cannot claim it, and reads
        outside the scope it names are refused even while a scope is live.
        """
        token = _CHECKER_READS.set((scope.scope_id, scope.generation))
        try:
            yield
        finally:
            _CHECKER_READS.reset(token)

    def is_live(self, scope: FixScope) -> bool:
        """Whether this exact scope is still the active one (id and generation)."""
        current = self._sweep()
        return (
            current is not None
            and current is scope
            and current.scope_id == scope.scope_id
            and current.generation == scope.generation
            and current.ended is None
        )

    def bind_checker_events(self, scope: FixScope, pod_name: str) -> None:
        """Bind the checker's Event read to one Pod it just discovered.

        Ignored unless ``scope`` is the live scope, so a check whose scope ended
        cannot widen its own selectors.
        """
        if self.is_live(scope) and isinstance(pod_name, str) and pod_name:
            scope.checker_event_selectors.add(f"involvedObject.name={pod_name}")

    def admission(self) -> tuple[FixScope, str, int] | None:
        scope = self._sweep()
        return (scope, scope.scope_id, scope.generation) if scope is not None else None

    def active(self) -> FixScope | None:
        """The live scope after a sweep, or None (never frozen, ended or expired)."""
        return self._sweep()

    def observe(
        self, admission: tuple[FixScope, str, int] | None,
        server: str | None, tool: str | None, args: dict, result: Any,
    ) -> None:
        scope = self._sweep()
        # Learn the Loki datasource of every successful Loki read (scoped or
        # not), so a later freeze can bind it; a failed read proves nothing.
        if (
            tool == "query_loki_logs"
            and server == self.mapper.mappings.producers.get("LokiLog")
            and isinstance(args, dict)
            and isinstance(args.get("datasourceUid"), str)
            and args["datasourceUid"]
            and not getattr(result, "is_error", False)
        ):
            self.loki_datasources.add(args["datasourceUid"])
        if (
            admission is None or scope is not admission[0]
            or scope.scope_id != admission[1] or scope.generation != admission[2]
            or server != self.repo_server or self.check_read(server, tool, args) is not None
            or getattr(result, "is_error", False)
        ):
            return
        payload = _extract_result(result)
        if tool == "pull_request_read":
            if args.get("method") == "get_files":
                _learn_files(scope, payload)
            elif args.get("method") == "get_commits":
                _learn_commits(scope, payload)
        elif tool == "get_commit" and str(args.get("sha", "")).endswith("^1"):
            if isinstance(payload, dict) and isinstance(payload.get("sha"), str):
                parent = payload["sha"]
                scope.extra_commits.add(parent)
                for entry in scope.allowed:
                    if entry["tool"] == "get_file_contents":
                        revision = "sha" if "sha" in entry["args"] else "ref"
                        entry["args"][revision].add(parent)

    # -- lifetime ---------------------------------------------------------

    def answer_recorded(self) -> None:
        """A new ``answer_path`` record ends the scope instead of widening it."""
        self._end("new_answer")

    def end(self, reason: str) -> None:
        """``new_session`` or Apply end the scope (the reset swaps runtimes)."""
        self._end(reason)

    def status(self) -> dict[str, Any] | None:
        """What the viewer shows, or None. Read-only."""
        scope = self._sweep()
        if scope is None:
            return None
        return {
            "active": True,
            "scope_id": scope.scope_id,
            "generation": scope.generation,
            "run_id": scope.run_id,
            "repository": scope.repository,
            "path_file": scope.path_file,
            "path_sha256": scope.path_sha256,
            "expires_at": _epoch_iso(scope.expires_at),
            "nodes": _node_views(scope.nodes),
        }

    def _sweep(self) -> FixScope | None:
        scope = self._scope
        if scope is not None and scope.ended is None and time.time() >= scope.expires_at:
            self._end("expiry")
        return self._scope

    def _end(self, reason: str) -> None:
        scope = self._scope
        self._scope = None
        if scope is None or scope.ended is not None:
            return
        scope.ended = reason
        if scope.workdir:
            shutil.rmtree(scope.workdir, ignore_errors=True)
        self.ledger.record_fix_scope(
            event="ended",
            scope_id=scope.scope_id,
            generation=scope.generation,
            run_id=self.run_id,
            ended=reason,
            ended_at=_now_iso(),
        )

    # -- freezing ---------------------------------------------------------

    def freeze(self, scope_id: Any = None, generation: Any = None) -> dict[str, Any]:
        """No arguments: freeze (or return) the scope of the last found answer.

        With ``scope_id`` and ``generation``: re-check that exact scope. A
        stale pair (ended, expired or superseded) is refused; it can never
        resurrect an old scope.
        """
        if (scope_id is None) != (generation is None):
            raise ToolError(FIX_SCOPE_ARGS_ERROR)
        if scope_id is not None:
            scope = self._sweep()
            if (
                scope is None
                or scope.scope_id != scope_id
                or scope.generation != generation
            ):
                raise ToolError(FIX_SCOPE_REFUSALS[STALE_SCOPE])
            return self.describe(scope)
        scope = self._sweep()
        if scope is not None:
            return self.describe(scope)  # idempotent while the scope is live
        try:
            scope = self._freeze_new()
        except _Refusal as refusal:
            raise ToolError(FIX_SCOPE_REFUSALS[refusal.reason]) from None
        return self.describe(scope)

    def _freeze_new(self) -> FixScope:
        record = self.ledger.last_answer
        if not record or not record.get("found") or not record.get("path_subgraph_file"):
            # A partial answer names a gap, not a proven route: never freeze it.
            raise _Refusal(
                PARTIAL_ANSWER if record and record.get("partial") else NO_ANSWER
            )
        if self.repository is None:
            raise _Refusal(NO_REPOSITORY)
        filename = record["path_subgraph_file"]
        # The file name must be inside the session directory.
        if not isinstance(filename, str) or not filename or Path(filename).name != filename:
            raise _Refusal(PATH_MISSING)
        source = Path(self.ledger.directory) / filename
        if not source.is_file():
            raise _Refusal(PATH_MISSING)
        # Private copy first: the copy is what is checked and read, so
        # tampering with the original after the freeze changes nothing.
        workdir = tempfile.mkdtemp(prefix="karto-fix-scope-")
        copy = Path(workdir) / filename
        shutil.copyfile(source, copy)
        digest = _sha256(copy)
        if digest != record.get("path_subgraph_sha256"):
            shutil.rmtree(workdir, ignore_errors=True)
            raise _Refusal(DIGEST_MISMATCH)
        nodes = _read_nodes(copy)

        # The app repository must be proven by the path's own records, and
        # every repository named must be configured (app or config; config
        # nodes freeze as context-only below).
        owner_repo = self.repository
        repos = set()
        for node in nodes:
            repo = node["props"].get("repo")
            if node["type"] == "PullRequest" and repo is None:
                shutil.rmtree(workdir, ignore_errors=True)
                raise _Refusal(MULTI_REPO)  # provenance ambiguous
            if repo is not None:
                repos.add(str(repo).lower())
        if owner_repo not in repos or not repos <= set(self.repositories):
            shutil.rmtree(workdir, ignore_errors=True)
            raise _Refusal(MULTI_REPO)  # foreign, config-only or unproven

        for node in nodes:
            node["role"] = self._role(node)
        owner, _, repo = owner_repo.partition("/")
        self._generation += 1
        scope = FixScope(
            scope_id=register_minted_id(uuid.uuid4().hex),
            generation=self._generation,
            run_id=self.run_id,
            repository=owner_repo,
            path_file=filename,
            path_sha256=digest,
            question=str(record.get("question") or ""),
            nodes=nodes,
            allowed=[],
            action_targets=derive(nodes),
            created_at=_now_iso(),
            expires_at=time.time() + self.ttl,
            workdir=workdir,
        )
        scope.checker_pod_selectors = self._pod_selectors(scope, nodes)
        scope.allowed, scope.checker_allowed = self._allowed(scope, nodes, owner, repo)
        self._scope = scope
        self.ledger.record_fix_scope(
            event="frozen",
            scope_id=scope.scope_id,
            generation=scope.generation,
            run_id=self.run_id,
            repository=scope.repository,
            path_file=scope.path_file,
            path_sha256=scope.path_sha256,
            nodes=_node_views(scope.nodes),
            allowed_reads=self._allowed_view(scope),
            action_targets=scope.action_targets,
            expires_at=_epoch_iso(scope.expires_at),
            frozen_at=scope.created_at,
        )
        return scope

    def _allowed(
        self, scope: FixScope, nodes: list[dict[str, Any]], owner: str, repo: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The fix-phase dependency set with exact targets (spec stage 2), plus
        the checker-private discovery entries.

        The path's own resources (the PR, its commits/files/diff, the commits,
        the pods and the alerts) plus the documented dependencies: the merge
        commit's first parent (``get_commit`` with ``sha: "<merge>^1"``) and
        file contents at the merge commit, its first parent and the base
        branch, for the files the PR touched. The ``path`` and learned-``sha``
        sets are the scope's own sets, so targets learned from an allowed read
        are matched exactly from then on. Config-repository nodes are
        context-only: no read targets them (v1).
        """
        base_refs: set[str] = set()
        shas: set[str] = set()
        pull_numbers: set[str] = set()
        for node in nodes:
            if self._is_config_node(node):
                continue
            if node["type"] == "Commit":
                sha = _short_key(node["key"])
                shas.add(sha)
                shas.add(sha + "^1")
            if node["type"] == "PullRequest":
                pull_numbers.add(_norm("pullNumber", _short_key(node["key"])))
                base_ref = node["props"].get("base_ref")
                if isinstance(base_ref, str) and base_ref:
                    base_refs.add(base_ref)
        refs = set(shas) | base_refs
        allowed: list[dict[str, Any]] = [
            # the path's pull requests: details, commits, files and diff
            {
                "server": self.repo_server,
                "tool": "pull_request_read",
                "args": {
                    "method": {m for m in PR_METHODS},
                    "owner": {_norm("owner", owner)},
                    "repo": {_norm("repo", repo)},
                    "pullNumber": pull_numbers,
                },
            },
            # the path's commits and their first parents
            {
                "server": self.repo_server,
                "tool": "get_commit",
                "args": {
                    "owner": {_norm("owner", owner)},
                    "repo": {_norm("repo", repo)},
                    "sha": {_norm("sha", s) for s in shas},
                },
            },
            # the commits the pull request lists (learned from get_commits)
            {
                "server": self.repo_server,
                "tool": "get_commit",
                "args": {
                    "owner": {_norm("owner", owner)},
                    "repo": {_norm("repo", repo)},
                    "sha": scope.extra_commits,
                },
            },
            # file contents at the merge commit, its first parent and the base
            # branch, for the files the PR touched (learned)
            {
                "server": self.repo_server,
                "tool": "get_file_contents",
                "args": {
                    "owner": {_norm("owner", owner)},
                    "repo": {_norm("repo", repo)},
                    "path": scope.files,
                    "ref": {_norm("ref", r) for r in refs},
                },
            },
            {
                "server": self.repo_server,
                "tool": "get_file_contents",
                "args": {
                    "owner": {_norm("owner", owner)},
                    "repo": {_norm("repo", repo)},
                    "path": scope.files,
                    "sha": {_norm("sha", s) for s in shas},
                },
            },
        ]
        for node in nodes:
            if node["type"] == "Pod":
                name = node["props"].get("name")
                namespace = node["props"].get("namespace")
                if isinstance(name, str) and isinstance(namespace, str):
                    pod_server = self.mapper.mappings.producers.get("Pod")
                    allowed.append(
                        {
                            "server": pod_server,
                            "tool": "pods_get",
                            "args": {"name": {name}, "namespace": {namespace}},
                        }
                    )
                    allowed.append(
                        {
                            "server": pod_server,
                            "tool": "pods_log",
                            "args": {"name": {name}, "namespace": {namespace}},
                        }
                    )
                    # Loki history for the same on-path Pod: the LogQL stream
                    # selector must bind exactly this namespace and pod
                    # (conservative equality-only matcher; see _matches), and
                    # the datasource must be one seen on a past Loki read this
                    # session; without one the read cannot be bound and no
                    # Loki entry is allowed (multi-cluster boundary).
                    loki_server = self.mapper.mappings.producers.get("LokiLog")
                    if loki_server is not None and self.loki_datasources:
                        allowed.append(
                            {
                                "server": loki_server,
                                "tool": "query_loki_logs",
                                "args": {
                                    "logql": {"namespace": {namespace}, "pod": {name}},
                                    "datasourceUid": set(self.loki_datasources),
                                },
                            }
                        )
            elif node["type"] == "Alert":
                rule_uid = node["props"].get("rule_uid")
                if isinstance(rule_uid, str) and rule_uid:
                    allowed.append(
                        {
                            "server": self.mapper.mappings.producers.get("Alert"),
                            "tool": "alerting_rules_read",
                            "args": {"operation": {"get"}, "rule_uid": {rule_uid}},
                        }
                    )
        # Workload-bound pod and event reads for a Deployment restart target so
        # post-action health checks can find the replacement Pod (different name
        # from the deleted path Pod) and check its events. They are checker-only
        # entries, never public scope reads: `pods_get` on the deleted path Pod
        # cannot discover the replacement's generated name. The executable
        # restart is a Pod delete, which recreates the Pod from the same
        # ReplicaSet template, so the frozen pod-template-hash labelSelector
        # names the replacement; the checker additionally publishes only rows
        # whose owner derives this exact Deployment. Cluster-wide pods_list,
        # every other namespace, unbound selectors and extra arguments stay
        # refused.
        pod_server = self.mapper.mappings.producers.get("Pod")
        checker_allowed: list[dict[str, Any]] = []
        for namespace in self._restart_namespaces(scope):
            checker_allowed.append(
                {
                    "server": pod_server,
                    "tool": "pods_list_in_namespace",
                    "args": {
                        "namespace": {namespace},
                        "labelSelector": scope.checker_pod_selectors,
                    },
                }
            )
            checker_allowed.append(
                {
                    "server": pod_server,
                    "tool": "events_list",
                    "args": {
                        "namespace": {namespace},
                        "fieldSelector": scope.checker_event_selectors,
                    },
                }
            )
        return allowed, checker_allowed

    @staticmethod
    def _pod_selectors(scope: FixScope, nodes: list[dict[str, Any]]) -> set[str]:
        """``labelSelector`` values for the frozen restart targets' path Pods.

        A Pod-delete restart keeps the ReplicaSet template, so the path Pod's
        ``pod-template-hash`` also labels its replacement. A target whose path
        Pod carries no usable hash gets no selector, and its discovery read
        stays refused."""
        wanted: set[str] = set()
        for target in scope.action_targets:
            if (
                target.get("kind") == "Deployment"
                and "restart" in (target.get("actions") or [])
            ):
                wanted.update(str(key) for key in target.get("from") or [])
        selectors: set[str] = set()
        for node in nodes:
            if node.get("type") != "Pod" or str(node.get("key", "")) not in wanted:
                continue
            props = node.get("props") or {}
            template_hash = props.get("template_hash")
            owner_name = props.get("owner_name")
            if (
                props.get("owner_kind") == "ReplicaSet"
                and isinstance(template_hash, str)
                and template_hash
                and isinstance(owner_name, str)
                and owner_name.endswith("-" + template_hash)
            ):
                selectors.add(f"pod-template-hash={template_hash}")
        return selectors

    @staticmethod
    def _restart_namespaces(scope: FixScope) -> list[str]:
        """The namespaces of the scope's Deployment restart targets."""
        return sorted(
            {
                target["namespace"]
                for target in scope.action_targets
                if target.get("kind") == "Deployment"
                and "restart" in (target.get("actions") or [])
                and isinstance(target.get("namespace"), str)
                and target["namespace"]
            }
        )

    # -- views ------------------------------------------------------------

    def _role(self, node: dict[str, Any]) -> str:
        """Node role in the fix: config-repository nodes are context-only
        whatever their type (v1); everything else follows the type table."""
        if self._is_config_node(node):
            return "context"
        return ROLES.get(node["type"], "context")

    def _is_config_node(self, node: dict[str, Any]) -> bool:
        repo = str(node["props"].get("repo", "")).lower()
        return self.repositories.get(repo) == "config"

    def _proves_repository(self, args: Any) -> bool:
        if not isinstance(args, dict):
            return False
        owner = _norm("owner", args.get("owner"))
        repo = _norm("repo", args.get("repo"))
        return f"{owner}/{repo}" in self.repositories

    def _allowed_view(self, scope: FixScope) -> list[dict[str, Any]]:
        out = []
        for entry in scope.allowed:
            args: dict[str, Any] = {}
            for name, values in entry["args"].items():
                if name == "logql" and isinstance(values, dict):
                    # The Loki entry stores required selector labels, not a
                    # value set: show the selector the agent must bind.
                    args[name] = (
                        "stream selector must bind "
                        + ", ".join(f'{k}="{v}"' for k, v in sorted(
                            (k, next(iter(vals))) for k, vals in values.items()
                        ))
                        + " (equality matchers only)"
                    )
                elif values:
                    args[name] = sorted(values)
                elif name == "path":
                    args[name] = "<filenames from this pull request's structured get_files records>"
            # An entry with no target beyond the pinned owner/repo names
            # nothing exact and is not shown.
            if not any(name not in ("owner", "repo") for name in args):
                continue
            out.append({"server": entry["server"], "tool": entry["tool"], "args": args})
        return out

    def describe(self, scope: FixScope) -> dict[str, Any]:
        out: dict[str, Any] = {
            "scope_id": scope.scope_id,
            "generation": scope.generation,
            "run_id": scope.run_id,
            "repository": scope.repository,
            "path_file": scope.path_file,
            "path_sha256": scope.path_sha256,
            "expires_at": _epoch_iso(scope.expires_at),
            "nodes": _node_views(scope.nodes),
            "allowed_reads": self._allowed_view(scope),
            "action_targets": scope.action_targets,
            "action_targets_note": ACTION_TARGETS_NOTE,
            "writes": "denied: this proxy is read-only and writes no change",
            "instruction": PROPOSAL_INSTRUCTION,
        }
        config_context = [
            {"type": n["type"], "key": n["key"]}
            for n in scope.nodes
            if self._is_config_node(n)
        ]
        if config_context:
            out["config_context"] = config_context
            out["config_note"] = (
                "the config-repository nodes are context-only evidence; no "
                "proposal targets the config repository"
            )
        return out


def _node_views(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": n["type"], "key": n["key"], "role": n["role"]} for n in nodes]


def register_fix_scope(proxy: Any, manager: FixScopeManager) -> Any:
    """Register ``fix_scope`` as a local tool on the runtime proxy.

    Like ``graph_path`` it is exempt from the write policy only as this
    function object, and its arguments go through the local-tool argument
    guard (a fixed message, never FastMCP's input echo).
    """

    @proxy.tool(name="fix_scope", description=FIX_SCOPE_DESCRIPTION)
    async def fix_scope(
        scope_id: str | None = None, generation: int | None = None
    ) -> dict:
        if (scope_id is None) != (generation is None):
            raise ToolError(FIX_SCOPE_ARGS_ERROR)
        return manager.freeze(scope_id, generation)

    return fix_scope
