"""Load ``proxy.yaml`` and assemble the one-graph-per-process runtime."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sys
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from .graph import SessionGraph
from .graph_tools import (
    DEFAULT_QUERY_TIMEOUT,
    GRAPH_NEIGHBOURS_ARGS_ERROR,
    GRAPH_PATH_ARGS_ERROR,
    GraphNeighboursTool,
    GraphPathTool,
    register_graph_neighbours,
    register_graph_path,
)
from .evidence import (
    EVIDENCE_ARGS_ERROR,
    EvidenceIndex,
    EvidenceQueryTool,
    register_evidence_query,
)
from .action_check import (
    ACTION_CHECK_ARGS_ERROR,
    ActionCheckTool,
    register_action_check,
)
from .fix_scope import FIX_SCOPE_ARGS_ERROR, FixScopeManager, register_fix_scope
from .handoff_bundle import (
    BUNDLE_ARGS_ERROR,
    check_target_template,
    register_handoff_bundle,
)
from .graph_query import (
    GRAPH_QUERY_ARGS_ERROR,
    GraphQueryTool,
    register_graph_query,
)
from .ledger import EvidenceLedger
from .mapper import (
    TOO_DEEP,
    Mapper,
    MappingSet,
    _DROP,
    _strip_secrets,
    load_mappings,
    load_yaml,
    normalize_registry_host,
    parse_payload,
)
from .tool_routing import GatewayRoute, ToolRouter, parse_routes, validate_upstream_names, validate_upstreams
from .policy import WRITES_DENY, WRITES_MODES, Refusal, WriteGuard
from .proxy import CallRecorder, LocalToolArgs, ToolCallRecord, build_proxy
from .redact import (
    MIN_CREDENTIAL,
    pin_credential_forms,
    redact,
    register_forwarded_secret,
    register_minted_id,
    register_secret,
)
from .routes import (
    PAST_ROUTES_ARGS_ERROR,
    PastRoutesTool,
    RoutesIndex,
    register_past_routes,
)

_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SINGLE_ENV_VAR_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

# RFC 7230 token: the only characters legal in a header field name.
HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
# The configured repositories: "owner/name", both parts non-empty.
_REPOSITORY_RE = re.compile(r"[^/\s]+/[^/\s]+")
_REPOSITORY_ROLES = frozenset({"app", "config"})


def valid_header_value(value: str) -> bool:
    # field-value = HTAB / visible ASCII / obs-text, with no leading or trailing
    # space or tab. Reject CR, LF, NUL and the other controls, and the edge
    # whitespace h11 also rejects: the transport would otherwise echo the whole
    # credential-bearing value in an "Illegal header value" error that FastMCP
    # logs. The value is rejected, never silently stripped or rewritten.
    if not value or value[0] in " \t" or value[-1] in " \t":
        return False
    return all(
        ch == "\t" or 0x20 <= ord(ch) <= 0x7E or 0x80 <= ord(ch) <= 0xFF
        for ch in value
    )


# One rule for which headers carry credentials, wherever the value comes from.
_CREDENTIAL_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
_CREDENTIAL_WORDS = ("token", "key", "secret", "password", "auth", "credential")
# A leading auth scheme ("Bearer ", "Basic ", "Token ") is not part of the secret.
_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*[ \t]+")


def is_credential_header(name: str) -> bool:
    lowered = name.lower()
    return lowered in _CREDENTIAL_HEADERS or any(
        word in lowered for word in _CREDENTIAL_WORDS
    )


def credential_part(value: str) -> str:
    """The secret in a credential header value, without its auth scheme.

    Any ``<scheme> <value>`` form, in any case: Bearer, bearer, Basic, Token,
    Digest, ...
    """
    return _SCHEME_RE.sub("", value, count=1).strip()


def basic_parts(value: str) -> tuple[str, str] | None:
    """``(user, password)`` for a Basic credential, None for other schemes.

    Raises ValueError (with no value in it) when a Basic credential does not
    decode to ``user:password``.
    """
    if not value.split() or value.split()[0].lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(credential_part(value), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        raise ValueError("not base64") from None
    user, colon, password = decoded.partition(":")
    if not colon:
        raise ValueError("no user:password")
    return user, password


def check_credential(upstream: str, header: str, value: str) -> None:
    """The one credential rule for page, ${VAR} and older store rows.

    The credential part (after any scheme) must be at least MIN_CREDENTIAL
    characters. Basic hides the real secret inside base64, so its decoded
    password gets the same minimum, and a Basic value that does not decode
    to ``user:password`` is refused. Errors never contain the value.
    """
    try:
        parts = basic_parts(value)
    except ValueError:
        raise ValueError(
            f"upstream {upstream!r} header {header!r}: the Basic credential "
            "is not base64 user:password"
        ) from None
    credential = parts[1] if parts is not None else credential_part(value)
    if len(credential.strip()) < MIN_CREDENTIAL:
        raise ValueError(
            f"upstream {upstream!r} header {header!r}: the credential is "
            f"shorter than {MIN_CREDENTIAL} characters"
        )


def credential_forms(value: str) -> list[str]:
    """Every form of a credential header value that is registered for
    scrubbing: the full value, its credential part and, for Basic, the
    decoded ``user:password`` and the password alone. Forms shorter than
    the minimum are skipped by ``register_secret``."""
    forms = [value, credential_part(value)]
    parts = basic_parts(value)  # already validated in _resolve_headers
    if parts is not None:
        forms += [f"{parts[0]}:{parts[1]}", parts[1]]
    return forms


def check_header_template(upstream: str, name: str, template: str) -> None:
    """A credential header in proxy.yaml must take its secret from ``${VAR}``.

    Secrets do not belong in a config file, so a literal one is refused (the
    error names the upstream and header, never the value). An auth scheme
    before the variable is fine: ``Bearer ${TOKEN}``.
    """
    if not is_credential_header(name):
        return
    if credential_part(_ENV_VAR_RE.sub("", template)):
        raise ValueError(
            f"upstream {upstream!r} header {name!r} holds a literal credential: "
            "use an environment variable (${VAR}) or the Connections page, "
            "never a value in proxy.yaml"
        )


@dataclass(frozen=True)
class Upstream:
    name: str
    prefix: str
    command: tuple[str, ...] | None
    url: str | None
    env: tuple[str, ...]
    headers: tuple[tuple[str, str], ...] = ()
    # Literal header values set on the Connections page. Never substituted from
    # the environment and never part of repr, so a logged Upstream leaks nothing.
    secret_headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    kind: str = "direct"
    routes: tuple[GatewayRoute, ...] = ()
    registry: str | None = None
    # Optional upstreams whose env header variables are unset/empty seed disabled.
    enabled: bool = True


@dataclass(frozen=True)
class RepositoryEntry:
    """One configured repository and its role (config-lineage design).

    ``app`` — the repository a session investigates and fixes (fix proposals
    allowed). ``config`` — GitOps evidence only: read-only, and context-only in
    fix_scope. The read-only policy and the per-repository method allowlist
    apply to both.
    """

    name: str  # "owner/name", lowercased
    role: str  # "app" or "config"


@dataclass(frozen=True)
class HandoffTarget:
    """One "send to a fixing agent" command line for the Hand off panel.

    ``command`` is a template with ``{repo}`` and ``{brief}``; the panel shows
    and copies the rendered line (arguments shell-quoted), never executes it.
    """

    name: str
    command: str


@dataclass(frozen=True)
class ProxySettings:
    mappings_dir: Path
    node_cap: int
    upstreams: tuple[Upstream, ...]
    evidence_root: Path = Path("evidence")
    query_timeout: float = DEFAULT_QUERY_TIMEOUT

    def repo_roles(self) -> dict[str, str]:
        """Configured repository name to role, for the mapper and fix_scope."""
        return {entry.name: entry.role for entry in self.repositories}

    def app_repository(self) -> str | None:
        """The one app repository (fix proposals), or None."""
        for entry in self.repositories:
            if entry.role == "app":
                return entry.name
        return None

    def registry_hosts(self) -> dict[str, str]:
        """Registry attribution comes from explicit upstream or route configuration."""
        hosts: dict[str, str] = {}
        for upstream in self.upstreams:
            if upstream.kind == "gateway":
                for route in upstream.routes:
                    if route.registry:
                        hosts[route.server] = route.registry
            elif upstream.registry:
                hosts[upstream.name] = upstream.registry
        return hosts

    # Upstream write tools: "deny" (default, listed and refused) or "hide"
    # (omitted from tools/list; calls still refused). See policy.py.
    writes: str = WRITES_DENY
    # The repositories a session may investigate, with their roles (the
    # ``repositories:`` setting; ``repository:`` is the alias for one app
    # entry). Without them nothing is pinned and fix_scope freezes no scope.
    repositories: tuple[RepositoryEntry, ...] = ()
    # Handoff bundle targets for the viewer's Hand off panel (handoff_bundle.py).
    handoff_targets: tuple[HandoffTarget, ...] = ()
    connection_mode: str = "direct"


def load_settings(path: str | Path) -> ProxySettings:
    path = Path(path)
    data = load_yaml(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping")
    mappings = data.get("mappings")
    if not isinstance(mappings, str) or not mappings:
        raise ValueError(f"{path} needs a mappings directory")
    mappings_dir = (path.parent / mappings).resolve()
    node_cap = data.get("node_cap", 500)
    if not isinstance(node_cap, int) or node_cap < 1:
        raise ValueError(f"{path}: node_cap must be a positive integer")
    evidence_root_raw = data.get("evidence_root", "./evidence")
    if not isinstance(evidence_root_raw, str) or not evidence_root_raw:
        raise ValueError(f"{path}: evidence_root must be a directory path")
    evidence_root = (path.parent / evidence_root_raw).resolve()
    query_timeout = data.get("query_timeout", DEFAULT_QUERY_TIMEOUT)
    if not isinstance(query_timeout, (int, float)) or query_timeout <= 0:
        raise ValueError(f"{path}: query_timeout must be a positive number")
    writes = data.get("writes", WRITES_DENY)
    if not isinstance(writes, str) or writes not in WRITES_MODES:
        raise ValueError(
            f"{path}: writes must be \"deny\" or \"hide\" (the proxy is read-only; "
            "no other value exists)"
        )
    repositories = _parse_repositories(path, data)
    handoff_raw = data.get("handoff", {})
    if not isinstance(handoff_raw, dict):
        raise ValueError(f"{path}: handoff must be a mapping")
    targets_raw = handoff_raw.get("targets", [])
    if not isinstance(targets_raw, list):
        raise ValueError(f"{path}: handoff.targets must be a list")
    handoff_targets: list[HandoffTarget] = []
    for raw in targets_raw:
        name = raw.get("name") if isinstance(raw, dict) else None
        command = raw.get("command") if isinstance(raw, dict) else None
        if not isinstance(name, str) or not name:
            raise ValueError(
                f"{path}: handoff.targets entries need a non-empty name"
            )
        try:
            check_target_template(command)
        except ValueError as exc:
            raise ValueError(f"{path}: handoff.targets {name!r} {exc}") from None
        handoff_targets.append(HandoffTarget(name=name, command=command))
    upstreams_raw = data.get("upstreams")
    if not isinstance(upstreams_raw, dict) or not upstreams_raw:
        raise ValueError(f"{path} needs upstreams")
    upstreams: list[Upstream] = []
    for name, raw in upstreams_raw.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"{path}: upstream names must be strings")
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: upstream {name!r} must be a mapping")
        kind = raw.get("kind", "direct")
        if kind not in ("direct", "gateway"):
            raise ValueError("upstream kind must be direct or gateway")
        if kind != "gateway" and "routes" in raw:
            raise ValueError("routes require kind: gateway")
        routes = parse_routes(raw.get("routes", []))
        prefix = raw.get("prefix", name)
        if prefix != name:
            raise ValueError(
                f"{path}: upstream {name!r} must use the same prefix "
                "(FastMCP uses the server key as the tool prefix)"
            )
        command = raw.get("command")
        url = raw.get("url")
        if (command is None) == (url is None):
            raise ValueError(
                f"{path}: upstream {name!r} needs exactly one of command or url"
            )
        if command is not None:
            if not isinstance(command, list) or not command or not all(
                isinstance(part, str) and part for part in command
            ):
                raise ValueError(
                    f"{path}: upstream {name!r}.command must be a list of strings"
                )
            command_tuple = tuple(command)
        else:
            if not isinstance(url, str) or not url:
                raise ValueError(f"{path}: upstream {name!r}.url must be a string")
            command_tuple = None
        env = raw.get("env") or []
        if not isinstance(env, list) or not all(
            isinstance(item, str) and item for item in env
        ):
            raise ValueError(
                f"{path}: upstream {name!r}.env must be a list of variable names"
            )
        headers_raw = raw.get("headers") or {}
        if not isinstance(headers_raw, dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in headers_raw.items()
        ):
            raise ValueError(
                f"{path}: upstream {name!r}.headers must be a mapping of strings"
            )
        if headers_raw and url is None:
            raise ValueError(
                f"{path}: upstream {name!r}.headers apply only to url upstreams"
            )
        for header, template in headers_raw.items():
            try:
                check_header_template(name, header, template)
            except ValueError as exc:
                raise ValueError(f"{path}: {exc}") from None
        optional = raw.get("optional", False)
        if not isinstance(optional, bool):
            raise ValueError(f"{path}: upstream {name!r}.optional must be true or false")
        enabled = True
        if optional:
            env_vars = {
                match.group(1)
                for template in headers_raw.values()
                for match in _ENV_VAR_RE.finditer(template)
            }
            if env_vars and any(not os.environ.get(var) for var in env_vars):
                enabled = False
        registry_raw = raw.get("registry")
        registry: str | None = None
        if registry_raw is not None:
            if kind == "gateway":
                raise ValueError(
                    f"{path}: upstream {name!r}: registry belongs on a gateway route, not on the gateway itself"
                )
            registry = normalize_registry_host(registry_raw)
            if registry is None:
                raise ValueError(
                    f"{path}: upstream {name!r}.registry must be a valid OCI registry host[:port] or http(s) URL"
                )
        upstreams.append(
            Upstream(
                name=name,
                prefix=prefix,
                command=command_tuple,
                url=url if isinstance(url, str) else None,
                env=tuple(env),
                headers=tuple(headers_raw.items()),
                kind=kind,
                routes=routes,
                registry=registry,
                enabled=enabled,
            )
        )
    validate_upstream_names(u.name for u in upstreams)
    has_gateway = any(u.kind == "gateway" for u in upstreams)
    connection_mode = data.get("connection_mode", "gateway" if has_gateway else "direct")
    if connection_mode not in ("direct", "gateway"):
        raise ValueError("connection_mode must be direct or gateway")
    if has_gateway:
        validate_upstreams(upstreams, load_mappings(mappings_dir).servers)
    return ProxySettings(
        mappings_dir=mappings_dir,
        node_cap=node_cap,
        upstreams=tuple(upstreams),
        evidence_root=evidence_root,
        query_timeout=float(query_timeout),
        writes=writes,
        repositories=repositories,
        handoff_targets=tuple(handoff_targets),
        connection_mode=connection_mode,
    )


def _parse_repositories(path: Path, data: Mapping[str, Any]) -> tuple[RepositoryEntry, ...]:
    """``repositories:`` entries with roles; ``repository:`` is the
    backward-compatible alias for one app repository (both is an error)."""
    legacy = data.get("repository")
    raw = data.get("repositories")
    if legacy is not None and raw is not None:
        raise ValueError(
            f"{path}: give either repository (one app repository) or "
            "repositories, not both"
        )
    if legacy is not None:
        if not isinstance(legacy, str):
            raise ValueError(
                f"{path}: repository must be \"owner/name\" "
                "(the one app repository a session may investigate and fix)"
            )
        env_match = _SINGLE_ENV_VAR_RE.fullmatch(legacy.strip())
        if env_match is not None:
            variable = env_match.group(1)
            resolved = os.environ.get(variable, "").strip()
            if not resolved:
                return ()
            if not _REPOSITORY_RE.fullmatch(resolved):
                raise ValueError(
                    f"{path}: {variable} must be \"owner/name\" "
                    "(the one app repository a session may investigate and fix)"
                )
            return (RepositoryEntry(name=resolved.lower(), role="app"),)
        if not _REPOSITORY_RE.fullmatch(legacy):
            raise ValueError(
                f"{path}: repository must be \"owner/name\" "
                "(the one app repository a session may investigate and fix)"
            )
        return (RepositoryEntry(name=legacy.lower(), role="app"),)
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{path}: repositories must be a non-empty list")
    entries: list[RepositoryEntry] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError(f"{path}: repositories entries must be mappings")
        name = item.get("name")
        role = item.get("role")
        if not isinstance(name, str) or not _REPOSITORY_RE.fullmatch(name):
            raise ValueError(f"{path}: repositories entries need name: \"owner/name\"")
        if role not in _REPOSITORY_ROLES:
            raise ValueError(
                f"{path}: repositories {name!r} role must be "
                "\"app\" (fix proposals allowed) or \"config\" (read-only evidence)"
            )
        name = name.lower()
        if name in seen:
            raise ValueError(f"{path}: duplicate repository {name!r}")
        seen.add(name)
        entries.append(RepositoryEntry(name=name, role=role))
    if sum(entry.role == "app" for entry in entries) > 1:
        raise ValueError(
            f"{path}: at most one app repository (fix_scope proposes against "
            "one repository)"
        )
    return tuple(entries)


def _resolve_headers(upstream: Upstream) -> dict[str, str]:
    """Substitute ``${ENV_VAR}`` from the process environment.

    A missing variable is a clear startup error. Resolved values are handed to
    the transport and never logged or stored; only the templates live in the
    settings. Names and values are validated as HTTP header characters before
    the transport is built, so an invalid value is rejected at startup with an
    error that names only the upstream and header, never the value itself.
    """
    resolved: dict[str, str] = {}
    # (header, credential) pairs: every credential header (by name) and every
    # page token or secret header, however its value was written.
    credentials: list[tuple[str, str]] = []
    for name, template in upstream.headers:
        # Also covers store rows seeded before literal credentials were refused.
        check_header_template(upstream.name, name, template)

        def substitute(match: re.Match[str]) -> str:
            variable = match.group(1)
            if variable not in os.environ:
                raise ValueError(
                    f"upstream {upstream.name!r} header {name!r} references "
                    f"missing environment variable {variable}"
                )
            return os.environ[variable]

        value = _ENV_VAR_RE.sub(substitute, template)
        if not HEADER_NAME_RE.match(name):
            raise ValueError(
                f"upstream {upstream.name!r} header {name!r} is not a valid "
                "HTTP header name"
            )
        if not valid_header_value(value):
            raise ValueError(
                f"upstream {upstream.name!r} header {name!r} has an invalid "
                "HTTP header value"
            )
        resolved[name] = value
        if is_credential_header(name):
            credentials.append((name, credential_part(value)))
    for name, value in upstream.secret_headers:
        if not HEADER_NAME_RE.match(name) or not valid_header_value(value):
            raise ValueError(
                f"upstream {upstream.name!r} header {name!r} is not valid"
            )
        # Always a credential; the scheme is split off exactly as for yaml.
        credentials.append((name, credential_part(value)))
        resolved[name] = value
    # One rule for every credential source (proxy.yaml env, the page, legacy
    # store rows): too short to scrub exactly means refused before anything
    # is forwarded. The message names the header, never the value. Other
    # headers (Accept, User-Agent, ...) get no minimum and are not registered.
    for name, _ in credentials:
        check_credential(upstream.name, name, resolved[name])
    # Registered before the transport exists, so the graph copy and every log
    # record scrub them exactly, however ordinary they look.
    for name, _ in credentials:
        for form in credential_forms(resolved[name]):
            register_secret(form)
    return resolved


def mcp_config(settings: ProxySettings) -> dict[str, Any]:
    servers: dict[str, Any] = {}
    for upstream in settings.upstreams:
        if upstream.url is not None:
            entry: dict[str, Any] = {"url": upstream.url}
            headers = _resolve_headers(upstream)
            if headers:
                entry["headers"] = headers
            servers[upstream.prefix] = entry
            continue
        command = list(upstream.command or ())
        if command[0] in {"python", "python3"}:
            command[0] = sys.executable
        entry = {"command": command[0], "args": command[1:]}
        env = {
            name: os.environ[name]
            for name in upstream.env
            if name in os.environ
        }
        # The same rule as a header credential: long enough to scrub, then
        # registered so an upstream that echoes it never reaches the graph.
        for name, value in env.items():
            if is_credential_header(name):
                check_credential(upstream.name, name, value)
                register_secret(value)
        if env:
            entry["env"] = env
        servers[upstream.prefix] = entry
    return {"mcpServers": servers}


def _called_at(record: ToolCallRecord) -> str:
    return record.called_at.isoformat().replace("+00:00", "Z")


def _sample_args(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The call's scalar arguments, redacted, for the draft dry run's replay.
    Never a list or mapping value (file bodies and the like stay out)."""
    return {
        name: value
        for name, value in redact(dict(arguments)).items()
        if isinstance(value, (str, int, float, bool))
    }


# The proxy's own tool names. The recorder skips them by name (an upstream
# tool with one of these names is refused by the guard before it is called);
# the write policy exempts only the proxy's own tool functions, by identity.
LOCAL_TOOLS = (
    "graph_path",
    "graph_neighbours",
    "graph_query",
    "evidence_query",
    "past_routes",
    "new_session",
    "fix_scope",
    "action_check",
    "draft_mapping",
    "handoff_bundle",
)


class ProxyRuntime:
    """One graph, one mapper and one startup run id per proxy process."""

    def __init__(
        self,
        settings: ProxySettings,
        *,
        graph: SessionGraph | None = None,
        lifespan: Any = None,
        mappings: MappingSet | None = None,
        data_dir: str | Path | None = None,
    ):
        from .resources import user_data_dir
        from .store import credential_fingerprint_key

        self.settings = settings
        self.data_dir = Path(data_dir) if data_dir is not None else user_data_dir()
        self._fingerprint_key = credential_fingerprint_key(self.data_dir)
        self._secret_header_names = {
            u.name: {name.lower() for name, _ in u.secret_headers}
            for u in settings.upstreams
        }
        self.run_id = register_minted_id(uuid.uuid4().hex)
        mappings = mappings if mappings is not None else load_mappings(settings.mappings_dir)
        validate_upstreams(settings.upstreams, mappings.servers)
        router = ToolRouter(settings.upstreams)
        self.graph = graph or SessionGraph()
        self.mapper = Mapper(
            self.graph,
            mappings,
            node_cap=settings.node_cap,
            repositories=settings.repo_roles(),
            registries=settings.registry_hosts(),
        )
        self.ledger = EvidenceLedger(settings.evidence_root, self.run_id)
        # Stage 2: the fix scope freezes from the ledger's last answer and
        # restricts reads while it is live (fix_scope.py).
        self.fix_scope = FixScopeManager(
            mapper=self.mapper,
            ledger=self.ledger,
            run_id=self.run_id,
            repositories=settings.repo_roles(),
        )
        pod_server = self.mapper.mappings.producers.get("Pod")
        loki_server = self.mapper.mappings.producers.get("LokiLog")
        self.recorder = CallRecorder(
            (upstream.prefix for upstream in settings.upstreams),
            processor=self._process,
            on_recorded=self.ledger.record_call,
            fingerprint_headers=self._fingerprint_headers,
            retain_results=False,
            history_limit=100,
            local_tools=LOCAL_TOOLS,
            router=router,
            pod_log_servers=(pod_server,) if pod_server else ("kubernetes",),
            loki_log_servers=(loki_server,) if loki_server else ("grafana",),
        )
        # Read-only by default: every upstream write is refused before it is
        # forwarded (policy.py). Added before the recorder, so a refused call
        # never reaches the recorder or the upstream.
        self.guard = WriteGuard(
            (upstream.prefix for upstream in settings.upstreams),
            self.mapper.mappings.servers,
            on_refused=self._refused,
            scope=self.fix_scope,
            router=router,
            writes=settings.writes,
        )
        self.proxy = build_proxy(
            mcp_config(settings),
            recorder=self.recorder,
            lifespan=lifespan,
            guard=self.guard,
            namespaced=router.gateways,
        )
        self.guard.server = self.proxy
        # Cut 9: route shapes of past runs (routes.py), loaded once per
        # runtime at startup.
        self.routes = RoutesIndex.load(settings.evidence_root)
        self.graph_path = GraphPathTool(
            self.graph,
            self.mapper,
            self.ledger,
            query_timeout=settings.query_timeout,
            scope_manager=self.fix_scope,
            routes=self.routes,
        )
        self.graph_neighbours = GraphNeighboursTool(
            self.graph, self.mapper, query_timeout=settings.query_timeout
        )
        self.graph_query = GraphQueryTool(
            self.graph, self.mapper, query_timeout=settings.query_timeout
        )
        # Cross-session evidence from past runs' verified path exports
        # (evidence.py); the derived index is rebuilt under the data dir.
        self.evidence = EvidenceIndex.load(settings.evidence_root, self.data_dir)
        self.evidence_query = EvidenceQueryTool(self.evidence)
        self.past_routes = PastRoutesTool(self.routes)
        self.action_check = ActionCheckTool(
            proxy=self.proxy,
            fix_scope=self.fix_scope,
            recorder=self.recorder,
            ledger=self.ledger,
            mapper=self.mapper,
            router=router,
        )
        # Exempt from the write policy as these function objects, never by name.
        self.guard.local_fns = [
            register_graph_path(self.proxy, self.graph_path),
            register_graph_neighbours(self.proxy, self.graph_neighbours),
            register_graph_query(self.proxy, self.graph_query),
            register_evidence_query(self.proxy, self.evidence_query),
            register_past_routes(self.proxy, self.past_routes),
            register_fix_scope(self.proxy, self.fix_scope),
            register_action_check(self.proxy, self.action_check),
            register_handoff_bundle(self.proxy, self.fix_scope),
        ]
        self.proxy.add_middleware(
            LocalToolArgs(
                {
                    "graph_path": GRAPH_PATH_ARGS_ERROR,
                    "graph_neighbours": GRAPH_NEIGHBOURS_ARGS_ERROR,
                    "graph_query": GRAPH_QUERY_ARGS_ERROR,
                    "evidence_query": EVIDENCE_ARGS_ERROR,
                    "past_routes": PAST_ROUTES_ARGS_ERROR,
                    "fix_scope": FIX_SCOPE_ARGS_ERROR,
                    "action_check": ACTION_CHECK_ARGS_ERROR,
                    "handoff_bundle": BUNDLE_ARGS_ERROR,
                }
            )
        )
        self.recent_results: deque[dict[str, Any]] = deque(maxlen=20)
        self._closed = False
        self._stats_written = False

    def _fingerprint_headers(self, upstream: str, headers: Mapping[str, str]) -> list[dict[str, str]]:
        credentials = []
        for name, value in headers.items():
            name = name.lower()
            if not value or not (is_credential_header(name) or name in self._secret_header_names[upstream]):
                continue
            check_credential(upstream, name, value)
            # Forwarded tokens rotate: all forms register as one unit into
            # append-only buckets (never evicted, never a rebuild of the
            # permanent pattern), and the in-flight call pins its own forms.
            forms = credential_forms(value)
            register_forwarded_secret(forms)
            pin_credential_forms(forms)
            secret = credential_part(value) if name in {"authorization", "proxy-authorization"} else value
            kind = "bearer" if name == "authorization" and value.split()[0].lower() == "bearer" else name
            credentials.append({
                "kind": redact(kind),
                "fingerprint": hmac.new(self._fingerprint_key, secret.encode("utf-8"), hashlib.sha256).hexdigest()[:12],
            })
        return sorted(credentials, key=lambda c: (c["kind"], c["fingerprint"])) or [{"kind": "none", "fingerprint": "none"}]

    def _refused(self, refusal: Refusal) -> None:
        try:
            self.mapper.record_refused_call(
                refusal.call_id,
                refusal.server,
                refusal.tool,
                refusal.refused_at,
                refusal.reason,
                gateway=refusal.gateway,
            )
        finally:
            self.ledger.record_refusal(refusal)

    def _process(self, record: ToolCallRecord) -> None:
        self.ledger.count_tool_call(record.server, record.tool)
        # A failed read is not evidence about the resource: count it above,
        # but never map an ``isError`` result (or raised upstream error) into
        # the graph or recent_results.
        if record.upstream_error:
            return
        # Log reads keep no recent_results sample: raw arguments (the LogQL
        # query text, pod selectors) must never reach the draft_mapping
        # replay. Their metadata-only record still maps below.
        log_read = (
            (record.server in self.recorder.pod_log_servers and record.tool == "pods_log")
            or (
                record.server in self.recorder.loki_log_servers
                and record.tool in ("query_loki_logs", "query_loki_patterns")
            )
        )
        found = self.mapper.mappings.tool(record.server, record.tool)
        # Variants of one tool share ``source`` (enforced at load).
        if found is not None and found[1][0].source == "text" and record.text is not None:
            payload = record.text
        else:
            payload = record.result
        try:
            payload = redact(parse_payload(payload))
        except TOO_DEEP:
            return
        if not log_read:
            try:
                structured, _ = _strip_secrets(redact(parse_payload(record.result)))
                text, _ = _strip_secrets(redact(parse_payload(record.text)))
                sample = {
                    "server": record.server, "tool": record.tool,
                    "call_id": record.call_id, "called_at": _called_at(record),
                    "result": None if structured is _DROP else structured,
                    "text": None if text is _DROP else text,
                    "args": _sample_args(record.arguments),
                }
                if len(json.dumps(sample).encode()) <= 64 * 1024:
                    self.recent_results.append(sample)
            except (TypeError, ValueError, *TOO_DEEP):
                pass
        mapped = self.mapper.map_call(
            record.server,
            record.tool,
            payload,
            call_id=record.call_id,
            called_at=_called_at(record),
            gateway=record.gateway,
            # Call arguments can reach repository-qualified keys and properties.
            args=redact(dict(record.arguments)),
        )
        if record.credentials is not None:
            self.graph.db.execute(
                "MATCH (t:ToolCall {key: $key}) SET t.upstream = $upstream, "
                "t.credential_kinds = $kinds, t.credential_fingerprints = $fingerprints",
                {"key": record.call_id, "upstream": redact(record.upstream),
                 "kinds": [c["kind"] for c in record.credentials],
                 "fingerprints": [c["fingerprint"] for c in record.credentials]},
            ).consume()
        if mapped.empty_result:
            self.ledger.count_empty_result(record.server, record.tool)

    async def stop_upstreams(self) -> None:
        """Stop the stdio upstream subprocesses this runtime started."""
        for transport in getattr(self.proxy, "stdio_transports", ()):
            try:
                await transport.disconnect()
            except Exception:
                pass

    def write_stats(self) -> None:
        """Finalize join statistics and checked counts; failed writes can retry."""
        if not self._stats_written:
            self.ledger.write_join_stats(self.mapper)
            self.ledger.write_checked(self.graph)
            self._stats_written = True

    def close(self) -> None:
        # Idempotent: the serve lifespan writes the stats before Uvicorn
        # re-raises SIGTERM, and the outer fallback may call close again.
        # Marked closed only once every step succeeded, so a failed write
        # (e.g. an unwritable evidence volume) can be retried.
        if self._closed:
            return
        self.write_stats()
        self.graph.close()
        self._closed = True


def build_runtime(
    path: str | Path = "proxy.yaml",
    *,
    evidence_root: str | Path | None = None,
    lifespan: Any = None,
    data_dir: str | Path | None = None,
) -> ProxyRuntime:
    settings = load_settings(path)
    settings = replace(settings, upstreams=tuple(u for u in settings.upstreams if u.enabled))
    if evidence_root is not None:
        settings = replace(settings, evidence_root=Path(evidence_root).resolve())
    return ProxyRuntime(settings, lifespan=lifespan, data_dir=data_dir)
