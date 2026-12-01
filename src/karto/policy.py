"""Read-only by default: classify every upstream tool and refuse writes.

A tool is a READ only when its server's mapping file lists it in
``read_tools``, or the upstream marks it ``readOnlyHint: true`` and the
mapping does not list it in ``write_tools`` (the write-first override for
known mislabelled tools, such as Grafana's ``run_panel_query``). Everything
else is a WRITE: no annotations, ``readOnlyHint`` false or missing, and every
tool of a server with no mapping file ("Other MCP"). A tool that appeared, or
whose read-only hint or input schema changed, after the session first saw its
server's inventory is treated as a write until the session is reset.

Writes are refused before they reach the upstream. The refusal names the tool
only when the name is in the upstream inventory, and never echoes arguments.
If the check itself fails, the call is refused (fail closed).

Resources and prompts: ``resources/read`` and ``prompts/get`` are reads only
for servers that have a mapping file (the mapping is the review of that
server); for an Other MCP server they are refused. Any request type that is
not on ``ALLOWED_METHODS`` is refused. Local tools are exempt only as the
proxy's own registrations, never by name (``graph_path`` by its function
object on the runtime, ``new_session`` as the front's own tool): an upstream
tool that uses one of their names is refused.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable, Iterable, Mapping

from fastmcp.exceptions import NotFoundError, PromptError, ResourceError, ToolError
from fastmcp.server.middleware import Middleware
from mcp.shared.exceptions import MCPError

from .mapper import ServerMapping
from .proxy import split_exposed_name
from .redact import register_minted_id
from .tool_routing import ToolRouter

READ = "read"
WRITE = "write"
LOCAL = "local"  # one of the proxy's own tool functions

# Reason classes recorded for a refusal.
WRITE_DENIED = "write_denied"
INVENTORY_DRIFT = "inventory_drift"
CHECK_FAILED = "check_failed"
UNREVIEWED_SERVER = "unreviewed_server"  # resource or prompt of an Other MCP server
NAME_COLLISION = "name_collision"  # an upstream tool named like a local tool
METHOD_DENIED = "method_denied"  # a request type the proxy does not forward
# Stage 2 (fix_scope): a read outside the frozen fix scope, and a call that
# does not name the configured repository. See fix_scope.py.
OUTSIDE_FIX_SCOPE = "outside_fix_scope"
OUTSIDE_REPOSITORY = "outside_repository"

# The request types the proxy serves. Everything else is refused.
ALLOWED_METHODS = frozenset({
    "initialize",
    "server/discover",
    "ping",
    "logging/setLevel",
    "tools/list",
    "tools/call",
    "resources/list",
    "resources/templates/list",
    "resources/read",
    "prompts/list",
    "prompts/get",
})
# The proxy's own tool names; an upstream tool may never use one.
RESERVED_TOOL_NAMES = frozenset(
    {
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
    }
)
METHOD_ERROR_CODE = -32601  # JSON-RPC "method not found"

WRITES_DENY = "deny"  # default: list write tools and refuse calls with guidance
WRITES_HIDE = "hide"  # opt-in: omit refused write tools from tools/list (calls still refused)
WRITES_MODES = frozenset({WRITES_DENY, WRITES_HIDE})

INSTRUCTIONS = (
    "This proxy is read-only. Write tools are refused. "
    "To fix something, propose the change to the user."
)


def refusal_message(reason: str, tool: str | None) -> str:
    if reason == UNREVIEWED_SERVER:
        return (
            "This proxy is read-only: resources and prompts from a server "
            "without a mapping file are not sent upstream."
        )
    if reason == NAME_COLLISION and tool:
        return (
            f"This proxy is read-only: {tool} has the name of one of the proxy's "
            "own tools and was not sent upstream."
        )
    if reason == METHOD_DENIED:
        return "This proxy is read-only: this request type is not forwarded."
    if reason == OUTSIDE_FIX_SCOPE:
        if tool:
            return (
                f"This proxy is read-only: {tool} is outside the active fix scope "
                "and was not sent upstream."
            )
        return (
            "This proxy is read-only: this read is outside the active fix scope "
            "and was not sent upstream."
        )
    if reason == OUTSIDE_REPOSITORY:
        if tool:
            return (
                f"This proxy is read-only: {tool} is not for the configured "
                "repository and was not sent upstream."
            )
        return (
            "This proxy is read-only: this call is not for the configured "
            "repository and was not sent upstream."
        )
    if reason == WRITE_DENIED and tool:
        return f"This proxy is read-only: {tool} is a write tool and was not sent upstream."
    if reason == INVENTORY_DRIFT and tool:
        return (
            f"This proxy is read-only: {tool} changed after the session started, "
            "so it is treated as a write tool and was not sent upstream."
        )
    return "This proxy is read-only: this call could not be checked, so it was not sent upstream."


def classify(mapping: ServerMapping | None, tool: str, annotations: Any) -> str:
    """READ or WRITE for one upstream tool (its name without the server prefix)."""
    if mapping is None:
        return WRITE
    if tool in mapping.write_tools:
        return WRITE
    if tool in mapping.read_tools:
        return READ
    return READ if read_only_hint(annotations) is True else WRITE


def read_only_hint(annotations: Any) -> Any:
    if annotations is None:
        return None
    if isinstance(annotations, Mapping):
        return annotations.get("readOnlyHint")
    # MCP SDK v2 names the field read_only_hint (readOnlyHint on the wire).
    return getattr(annotations, "read_only_hint", None)


def fingerprint(tool: Any) -> str:
    """What must not change after the baseline: the read-only hint and the
    input schema."""
    schema = getattr(tool, "parameters", None)
    if schema is None:
        schema = getattr(tool, "input_schema", None)
    body = json.dumps(
        {"readOnlyHint": read_only_hint(getattr(tool, "annotations", None)), "schema": schema},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def count_tools(mapping: ServerMapping | None, tools: Iterable[Any]) -> dict[str, int]:
    """``{"reads": M, "writes": K}`` for one server's raw tool list (Test)."""
    reads = writes = 0
    for tool in tools:
        if classify(mapping, tool.name, getattr(tool, "annotations", None)) == READ:
            reads += 1
        else:
            writes += 1
    return {"reads": reads, "writes": writes}


@dataclass(frozen=True)
class Refusal:
    call_id: str
    server: str | None
    tool: str | None  # a tool or prompt name from the inventory, else None
    reason: str
    refused_at: str
    kind: str = "tool"  # tool, resource, prompt or request
    gateway: str | None = None


class WriteGuard(Middleware):
    """Refuses every upstream call that is not a read, before it is forwarded.

    ``server`` is the runtime proxy whose mounted upstreams are checked.
    ``local_fns`` are the functions of the proxy's own tools on that server;
    a tool is exempt only when it is one of them. The baseline inventory is
    taken per upstream server the first time the guard sees that server with
    tools; FastMCP's proxy keeps the upstream listing cached for a few minutes
    and refreshes it on every ``tools/list``, so a change shows up at the
    latest when the cache refreshes.

    ``scope`` (a FixScopeManager) is stage 2: while a fix scope is active no
    call passes unless the scope allows it with exact targets, and a call to
    the configured repository's server must name that repository. Arguments
    are compared transiently and never echoed, logged or stored.
    """

    def __init__(
        self,
        servers: Iterable[str],
        mappings: Mapping[str, ServerMapping],
        *,
        local_fns: Iterable[Any] = (),
        on_refused: Callable[[Refusal], None] | None = None,
        scope: Any = None,
        router: ToolRouter | None = None,
        writes: str = WRITES_DENY,
    ) -> None:
        if writes not in WRITES_MODES:
            raise ValueError('writes must be "deny" or "hide"')
        self.router = router or ToolRouter(())
        self.servers = tuple(servers)
        self.mappings = dict(mappings)
        self.local_fns = list(local_fns)
        self.on_refused = on_refused
        self.scope = scope
        self.writes = writes
        self.server: Any = None
        self.baseline: dict[str, dict[str, str]] = {}
        self.refused = 0

    @property
    def hide_writes(self) -> bool:
        return self.writes == WRITES_HIDE

    # -- refusals ---------------------------------------------------------

    def refuse(
        self, reason: str, server: str | None, name: str | None, kind: str, error: type
    ) -> Exception:
        """Record one refusal and return the error to raise. ``name`` is the
        exposed name, given only when it is in the upstream inventory."""
        gateway = server if server in self.router.gateways else None
        entry = self.router.tools.get(name) if kind == "tool" else None
        if entry is not None:
            gateway = entry.gateway
        refusal = Refusal(
            call_id=register_minted_id(uuid.uuid4().hex),
            server=server,
            tool=self._bare(name) if name else None,
            reason=reason,
            refused_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            kind=kind,
            gateway=gateway,
        )
        self.refused += 1
        if self.on_refused is not None:
            try:
                self.on_refused(refusal)
            except Exception:
                pass  # recording is best effort; the call is refused either way
        message = refusal_message(reason, name)
        if reason == OUTSIDE_REPOSITORY:
            names = ", ".join(sorted(getattr(self.scope, "repositories", {})))
            message += f" GitHub reads are limited to the configured repositories: {names}."
        if error is MCPError:
            return MCPError(METHOD_ERROR_CODE, message)
        return error(message)

    def is_local(self, component: Any) -> bool:
        fn = getattr(component, "fn", None)
        return fn is not None and any(fn is local for local in self.local_fns)

    # -- request types ----------------------------------------------------

    async def on_request(self, context: Any, call_next: Any) -> Any:
        if context.method not in ALLOWED_METHODS:
            raise self.refuse(METHOD_DENIED, None, None, "request", MCPError)
        return await call_next(context)

    # -- tools ------------------------------------------------------------

    async def on_list_tools(self, context: Any, call_next: Any) -> Any:
        tools = await call_next(context)
        if not self.hide_writes:
            return tools
        self._record_baseline(tools)
        return [tool for tool in tools if self._allows_listed_tool(tool)]

    def _allows_listed_tool(self, tool: Any) -> bool:
        """Whether ``tool`` stays visible in ``tools/list`` under ``writes: hide``.

        Fails closed: anything the read-only write policy would refuse (writes,
        write_tools overrides, Other MCP tools, unrouted gateway tools,
        reserved-name collisions, drifted tools, or check errors) is omitted.
        """
        try:
            if self.is_local(tool):
                return True
            entry = self.router.tools.get(tool.name)
            if entry is None or entry.server is None:
                return False
            if entry.original_name in RESERVED_TOOL_NAMES or entry.tool in RESERVED_TOOL_NAMES:
                return False
            if self.baseline.get(entry.upstream, {}).get(entry.original_name) != fingerprint(tool):
                return False
            return (
                classify(
                    self.mappings.get(entry.server),
                    entry.tool,
                    getattr(tool, "annotations", None),
                )
                == READ
            )
        except Exception:
            return False

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        name = context.message.name
        server = known = None
        try:
            current = await self.server.get_tool(name)
            if current is not None and self.is_local(current):
                verdict = LOCAL
            else:
                verdict, server, known = await self._check_tool(name, current)
        except Exception:
            verdict = CHECK_FAILED
        # Forwarded outside the try: an error from the tool itself is the
        # tool's own, never turned into a refusal.
        if verdict == LOCAL:
            return await call_next(context)
        args = deepcopy(dict(context.message.arguments or {}))
        admission = None
        # Stage 2: a live fix scope wins over the read/write verdict. Its
        # allowed set holds only reads with exact targets, so everything else
        # is refused as outside_fix_scope (writes stay denied either way).
        if (
            self.scope is not None and verdict not in (CHECK_FAILED, NAME_COLLISION)
            and (verdict == READ or self.scope.status() is not None)
        ):
            try:
                reason = self.scope.check_read(server, self._bare(name), args)
                if reason is None:
                    admission = self.scope.admission()
            except Exception:
                reason = CHECK_FAILED
            if reason is not None:
                raise self.refuse(reason, server, name if known else None, "tool", ToolError)
        if verdict == READ:
            result = await call_next(context)
            if self.scope is not None:
                try:
                    self.scope.observe(admission, server, self._bare(name), args, result)
                except Exception:
                    pass  # best effort: a failed learn never widens the scope
            return result
        raise self.refuse(verdict, server, name if known else None, "tool", ToolError)

    async def _check_tool(self, name: str, current: Any) -> tuple[str, str | None, bool]:
        """(verdict, server, whether the name is in the upstream inventory)."""
        if current is None:
            return CHECK_FAILED, None, False  # the caller's name, never echoed
        await self._ensure_baseline(name)
        entry = self.router.tools.get(name)
        if entry is None:
            return CHECK_FAILED, None, False
        if entry.original_name in RESERVED_TOOL_NAMES or entry.tool in RESERVED_TOOL_NAMES:
            return NAME_COLLISION, entry.server, True
        if entry.server is None:
            return WRITE_DENIED, None, True
        if self.baseline.get(entry.upstream, {}).get(entry.original_name) != fingerprint(current):
            return INVENTORY_DRIFT, entry.server, True
        verdict = classify(self.mappings.get(entry.server), entry.tool, current.annotations)
        return (READ if verdict == READ else WRITE_DENIED), entry.server, True

    # -- resources and prompts --------------------------------------------

    async def on_read_resource(self, context: Any, call_next: Any) -> Any:
        try:
            server = self._resource_server(str(context.message.uri))
        except Exception:
            server = None
        return await self._reviewed_read(server, None, "resource", ResourceError, context, call_next)

    async def on_get_prompt(self, context: Any, call_next: Any) -> Any:
        name = context.message.name
        server = known = None
        try:
            if await self.server.get_prompt(name) is not None:
                server, _ = self._split(name)
                known = name
        except Exception:
            server = None
        return await self._reviewed_read(server, known, "prompt", PromptError, context, call_next)

    async def _reviewed_read(
        self, server: str | None, name: str | None, kind: str, error: type,
        context: Any, call_next: Any,
    ) -> Any:
        if server is None:
            raise self.refuse(CHECK_FAILED, None, None, kind, error)
        if server in self.router.gateways or server not in self.mappings:
            raise self.refuse(UNREVIEWED_SERVER, server, name, kind, error)
        if self.scope is not None:
            try:
                reason = self.scope.check_read(server, None, {})
            except Exception:
                reason = CHECK_FAILED
            if reason is not None:
                raise self.refuse(reason, server, name, kind, error)
        try:
            return await call_next(context)
        except NotFoundError:
            # FastMCP's own "Unknown resource: <uri>" would echo the caller's text.
            raise self.refuse(CHECK_FAILED, server, None, kind, error) from None

    def _resource_server(self, uri: str) -> str | None:
        """The upstream that owns a resource URI: FastMCP namespaces a mounted
        server's URIs as ``scheme://<server>/...`` (none with one upstream)."""
        if len(self.servers) == 1:
            return self.servers[0]
        _, sep, rest = uri.partition("://")
        namespace = rest.split("/", 1)[0] if sep else ""
        return namespace if namespace in self.servers else None

    # -- inventory --------------------------------------------------------

    def _split(self, name: str) -> tuple[str, str]:
        try:
            return split_exposed_name(name, self.servers)
        except ValueError:
            if len(self.servers) == 1:
                return self.servers[0], name
            raise

    def _bare(self, name: str) -> str:
        entry = self.router.tools.get(name)
        return entry.tool if entry is not None else name

    def _record_baseline(self, tools: Iterable[Any]) -> None:
        tools = tuple(tools)
        for upstream in self.servers:
            if self.baseline.get(upstream):
                continue
            snapshot = {}
            for tool in tools:
                if self.is_local(tool):
                    continue
                entry = self.router.tools.get(tool.name)
                if entry is not None and entry.upstream == upstream:
                    snapshot[entry.original_name] = fingerprint(tool)
            if snapshot:
                self.baseline[upstream] = snapshot

    async def _ensure_baseline(self, name: str) -> None:
        entry = self.router.tools.get(name)
        if entry is not None and self.baseline.get(entry.upstream):
            return
        tools = await self.server.list_tools(run_middleware=False)
        self._record_baseline(tools)


class FrontGuard(Middleware):
    """The same policy on the fixed front server the agent talks to.

    The front resolves names before it delegates into the runtime, so without
    this an unknown name would fail in FastMCP with the caller's text echoed
    and no refusal recorded. Tools registered on the front itself (its local
    provider: ``new_session``) are exempt by that registration source, never
    by name: the front runs its local tool before any provider's, and an
    upstream tool only ever reaches the front through the runtime provider.
    Everything else is checked by the current runtime's guard, which records
    refusals in that runtime's ledger.
    """

    def __init__(self, front: Any, current: Callable[[], WriteGuard]):
        self.front = front
        self.current = current

    async def on_request(self, context: Any, call_next: Any) -> Any:
        return await self.current().on_request(context, call_next)

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        try:
            own = await self.front.local_provider.get_tool(context.message.name)
        except Exception:
            own = None
        if own is not None:
            return await call_next(context)
        return await self.current().on_call_tool(context, call_next)

    async def on_read_resource(self, context: Any, call_next: Any) -> Any:
        return await self.current().on_read_resource(context, call_next)

    async def on_get_prompt(self, context: Any, call_next: Any) -> Any:
        return await self.current().on_get_prompt(context, call_next)
