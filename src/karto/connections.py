"""The Connections page backend: tiles, Test, and the deliberate session reset.

Everything here runs on the owner event loop (the loop that owns the graph):
the viewer's handler threads schedule each operation onto it, so the SQLite
store, the graph and the runtime swap are never touched from two threads.

Apply is one deliberate session reset. The agent talks to a fixed front FastMCP
server whose only provider is the current runtime's proxy. A reset holds new
tool calls, waits for (then cancels) in-flight ones, closes the old runtime
(writing its join_stats), builds a new runtime with a new run UUID, and swaps
the mounted proxy and the viewer's reference. The agent's endpoint never
changes. ``new_session`` (the MCP tool and ``POST /api/session/new``) runs the
same reset with the current upstream settings, to start a fresh graph per
incident on a long-lived proxy. FastMCP 4 connections are stateless per request and keep no session
list to notify, so no ``tools/list_changed`` is sent: an agent that cached the
tool list re-lists or reconnects to see new tools.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

import anyio
import httpx2
import yaml
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers.fastmcp_provider import FastMCPProvider

from .config import ProxyRuntime, ProxySettings, Upstream, mcp_config
from .drafts import DRAFT_ARGS_ERROR, DRAFT_DESCRIPTION, DraftMappings
from .mapper import MappingError, ServerMapping, load_mappings
from .policy import (
    INSTRUCTIONS,
    READ,
    RESERVED_TOOL_NAMES,
    FrontGuard,
    classify,
    read_only_hint,
)
from .proxy import LocalToolArgs
from .redact import redact_text, scrub_known
from .store import NAME_RE, SettingsError, SettingsStore
from .tool_routing import ToolRouter

MAX_INVENTORY = 200
MAX_TOOL_NAME = 128
MAX_TOOL_DESCRIPTION = 512
TEST_TIMEOUT = 5.0
DRAIN_TIMEOUT = 10.0
MAX_REASON = 1000
REASON_ERROR = "new_session takes one optional argument, reason, a string"
NEW_SESSION_DESCRIPTION = (
    "Start a fresh, empty session graph for a NEW, unrelated investigation. "
    "Call it once at the start of a new incident, never in the middle of one: "
    "it discards the current graph (its answer evidence is kept in the ledger). "
    "Upstream servers stay the same. Optional `reason`, e.g. the alert name."
)
# Sent to every MCP client at initialize: a two-line question should work with
# no prompt engineering. Keep it short (about 200 words at most).
AGENT_INSTRUCTIONS = """\
Upstream calls build a session graph linking records across servers \
(alerts, pods, images, commits, PRs).
1. Fetch named records before graph_path: narrow reads, then exact image \
SHA, commit, PR. Alert lists are summaries; get rule detail for instance \
labels. For restarts/OOMKills read pods_log (previous=true) on the Pod, or \
query_loki_logs for history across restarts.
2. Call graph_path once after fetching. Keys: Pod:namespace/name, \
Alert:alertname/namespace/pod, Commit:owner/repo@full-sha, \
PullRequest:owner/repo#number; Stage/Freight/Application:namespace/name. \
Retry only after a hinted fetch or named candidate. Follow repository \
refusal guidance; repeated hints mean unavailable evidence, not guessing.
3. Answer with what is linked and time_order, never a cause; rollbacks \
need current-state checks. Edges carry `rules` and `match` (how values matched).
4. Put the result's mermaid in a ```mermaid block. Show partial paths too: \
a missing record is a data gap, not evidence of absence.
5. Call new_session only for a new, unrelated investigation.
6. past_routes lists earlier route shapes as suggestions, never causes: \
re-read current state.
7. graph_neighbours lists linked records with edges, receipts and source times.
8. graph_query runs one read-only Cypher statement over dated session \
observations.
9. evidence_query names past runs linking a record; text searches similar \
past incidents' summaries and fix briefs (dated, not current state)."""
# The "fix it" flow (spec: Handoff and scoped fixes, stage 2), as its own
# short block. It never mentions a write the proxy would make.
FIX_IT_INSTRUCTIONS = """\
"fix it": 1. Call fix_scope (no arguments) to freeze the last answer's path \
as the fix scope. 2. Re-check live state with only its allowed exact reads. \
3. Propose to a person what to revert or change and why (a path shows a link, \
not a proven cause), with the evidence digest, scope ID, exact commands (for \
example `git revert <sha>`, or `git revert -m 1 <sha>` for a merge commit), \
risks, and what to verify; if a simple revert will not do (files changed after \
the merge), propose the alternative. 4. Say plainly that nothing was written \
and the proxy is read-only.
At setup, use draft_mapping; a person approves on Connections and Apply activates it.
After the proposal, call handoff_bundle to write the fix brief bundle (local evidence only).
After a fix, call action_check(action_time=<when it ran>); report its result \
plainly, on fail propose next steps, do not retry."""
# The investigation steps above, the "fix it" paragraph, then the read-only
# policy (policy.py), last.
FRONT_INSTRUCTIONS = (
    AGENT_INSTRUCTIONS + "\n" + FIX_IT_INSTRUCTIONS + "\n" + INSTRUCTIONS
)
DEMO_NOTE = (
    "Replay demo: the fixture servers are preconfigured and editing is off, "
    "so the demo stays deterministic. Run karto serve to edit connections."
)


class _CallGate(Middleware):
    """Holds new tool calls during a reset and can cancel in-flight ones."""

    def __init__(self) -> None:
        self.held = False
        self._released: asyncio.Event | None = None
        self.scopes: set[anyio.CancelScope] = set()

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        if context.message.name == "new_session":
            # A reset itself: never held behind, drained or cancelled by a
            # reset. Its own lock serializes it with Apply.
            return await call_next(context)
        # Re-read the event on every turn: a waiter always ends up on the
        # event of the reset that is currently holding (resets are serialized
        # by LiveSession's lock, so there is at most one).
        while self.held and self._released is not None:
            await self._released.wait()
        with anyio.CancelScope() as scope:
            self.scopes.add(scope)
            try:
                return await call_next(context)
            finally:
                self.scopes.discard(scope)
        raise ToolError("the session was reset during this call; call it again")

    def hold(self) -> None:
        if not self.held:
            self._released = asyncio.Event()
        self.held = True

    def release(self) -> None:
        self.held = False
        if self._released is not None:
            self._released.set()

    async def drain(self, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self.scopes and loop.time() < deadline:
            await asyncio.sleep(0.05)
        for scope in list(self.scopes):
            scope.cancel()
        deadline = loop.time() + 2.0
        while self.scopes and loop.time() < deadline:
            await asyncio.sleep(0.01)


class LiveSession:
    """The fixed agent-facing server plus the swappable per-session runtime."""

    def __init__(
        self,
        settings: ProxySettings,
        *,
        lifespan: Any = None,
        data_dir: Any = None,
    ) -> None:
        self.base = settings
        self.data_dir = data_dir
        self.gate = _CallGate()
        self.front = FastMCP(
            "karto",
            instructions=FRONT_INSTRUCTIONS + (
                "\nGitHub reads are limited to "
                + ", ".join(sorted(settings.repo_roles()))
                + "."
                if settings.repositories else ""
            ),
            **({"lifespan": lifespan} if lifespan else {}),
        )
        self.front.add_middleware(self.gate)
        # Invalid arguments get a fixed message, never FastMCP's input echo.
        self.front.add_middleware(LocalToolArgs({"new_session": REASON_ERROR}))
        self.runtime = ProxyRuntime(settings, data_dir=self.data_dir)
        # Called with the new runtime right after each swap (the viewer's
        # SnapshotReader), so every reader moves with the runtime.
        self.on_swap: list[Callable[[ProxyRuntime], None]] = []
        self._lock = asyncio.Lock()
        self._provider = FastMCPProvider(self.runtime.proxy)
        self.front.add_provider(self._provider)

        # On the fixed front server, not the swappable runtime proxy, so the
        # tool outlives the runtime it replaces and the recorder never sees it.
        @self.front.tool(name="new_session", description=NEW_SESSION_DESCRIPTION)
        async def new_session(reason: str | None = None) -> dict:
            try:
                return await self.new_session(reason)
            except SettingsError as exc:
                raise ToolError(str(exc)) from None

        # The write policy on the front too: unknown names, resources, prompts
        # and request types are checked here with the current runtime's guard,
        # before FastMCP resolves (and would echo) them. new_session is exempt
        # as the front's own registration, never by name.
        self.front.add_middleware(FrontGuard(self.front, lambda: self.runtime.guard))

    def _mount(self, runtime: ProxyRuntime) -> None:
        self.front.providers.remove(self._provider)
        self._provider = FastMCPProvider(runtime.proxy)
        self.front.add_provider(self._provider)
        self.runtime = runtime

    async def new_session(self, reason: Any = None) -> dict[str, Any]:
        """A fresh graph with the current upstream settings."""
        if reason is not None and not isinstance(reason, str):
            raise SettingsError(REASON_ERROR)
        return await self.reset(None, reason=reason)

    async def reset(
        self,
        load_upstreams: Callable[[], tuple[Upstream, ...]] | None,
        *,
        reason: str | None = None,
        drain_timeout: float = DRAIN_TIMEOUT,
        load_connection_mode: Callable[[], str] | None = None,
    ) -> dict[str, Any]:
        """The one session reset (Apply and new_session). All or nothing, one
        at a time.

        ``load_upstreams`` is Apply's new upstream list; ``None`` (new_session)
        keeps the current runtime's settings. Either way a new runtime is built,
        so its upstream clients are new too (stdio subprocesses restart).
        The candidate runtime is built before the live one is touched, so
        invalid settings leave the current session, graph and viewer intact.
        The lock serializes whole resets (drain, swap, reader swap, teardown,
        release), so overlapping resets can never strand a call.
        """
        action = "apply" if load_upstreams is not None else "new_session"
        failed = f"{action} failed, session unchanged"
        # Redacted before it is stored or returned; never logged.
        reason = redact_text(reason)[:MAX_REASON] if reason else None
        async with self._lock:
            if load_upstreams is not None:
                settings = replace(
                    self.base, upstreams=load_upstreams(),
                    connection_mode=load_connection_mode() if load_connection_mode else self.runtime.settings.connection_mode,
                )
            else:
                settings = self.runtime.settings
            try:
                mcp_config(settings)  # e.g. a missing ${VAR}; messages hold no values
            except ValueError as exc:
                raise SettingsError(f"{failed}: {exc}") from None
            try:
                candidate = ProxyRuntime(
                    settings,
                    mappings=self.runtime.mapper.mappings if load_upstreams is None else None,
                    data_dir=self.data_dir,
                )
            except Exception:
                raise SettingsError(f"{failed}: bad config") from None
            self.gate.hold()
            try:
                await self.gate.drain(drain_timeout)
                old = self.runtime
                # The old session's required ledger data is written before the
                # swap is published, then the new session's reset record. If
                # either fails, the old session stays live and nothing changed
                # (its stats are rewritten at its real end). No await between
                # the writes and the swap, so no call can map into the old
                # graph after its stats.
                try:
                    old.write_stats()
                    try:
                        candidate.ledger.write_session(
                            previous_run_id=old.run_id, reason=reason, trigger=action
                        )
                    except Exception:
                        old._stats_written = False
                        raise
                except Exception:
                    candidate.graph.close()
                    raise SettingsError(
                        f"{failed}: the session's evidence could not be written"
                    ) from None
                # A reset ends the fix scope of the session it replaces.
                old.fix_scope.end(action)
                self._mount(candidate)
                for hook in self.on_swap:
                    hook(candidate)
                try:
                    old.close()  # stats are written; this closes the graph
                except Exception:
                    # The swap is done; a later close (shutdown) retries.
                    logging.getLogger(__name__).warning(
                        "the previous session graph could not be closed"
                    )
                finally:
                    await old.stop_upstreams()
            finally:
                self.gate.release()
            return {
                "previous_run_id": old.run_id,
                "run_id": candidate.run_id,
                "evidence_dir": str(candidate.ledger.directory),
                "join_stats_written": True,
            }

    def close(self) -> None:
        self.runtime.close()


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    stack = [exc]
    while stack and len(seen) < 50:
        item = stack.pop()
        if item in seen:
            continue
        seen.append(item)
        stack.extend(getattr(item, "exceptions", ()) or ())
        for linked in (item.__cause__, item.__context__):
            if linked is not None:
                stack.append(linked)
    return seen


def _classify(exc: BaseException, statuses: list[int]) -> str:
    # Only a fixed class name leaves this function: upstream exception text can
    # echo request headers, so it is never returned, logged or stored.
    if any(status in (401, 403) for status in statuses):
        return "unauthorized"
    chain = _chain(exc)
    if any(isinstance(e, (TimeoutError, httpx2.TimeoutException)) for e in chain):
        return "timeout"
    if any(isinstance(e, (httpx2.ConnectError, OSError)) for e in chain) or any(
        "failed to connect" in str(e) for e in chain
    ):
        return "unreachable"
    return "bad response"


async def probe(
    upstream: Upstream, mapping: ServerMapping | None, *, timeout: float = TEST_TIMEOUT,
    mappings: dict[str, ServerMapping] | None = None,
) -> dict[str, Any]:
    """A bounded ``list_tools`` against one upstream. Never calls a tool.

    Counts the mapped tools and, with the proxy's write policy, the reads and
    the writes it will refuse (policy.py).
    """
    try:
        settings = ProxySettings(mappings_dir=Path("."), node_cap=1, upstreams=(upstream,))
        entry = mcp_config(settings)["mcpServers"][upstream.prefix]
    except ValueError:
        # A missing ${VAR} or an invalid header: the credentials cannot be
        # sent, which the agent-facing contract reports as "unauthorized".
        return {"ok": False, "error": "unauthorized"}
    statuses: list[int] = []

    async def record(response: Any) -> None:
        statuses.append(response.status_code)

    def http_client(**kwargs: Any) -> httpx2.AsyncClient:
        kwargs.setdefault("timeout", httpx2.Timeout(timeout))
        return httpx2.AsyncClient(**kwargs, event_hooks={"response": [record]})

    target: Any
    if upstream.url is not None:
        target = StreamableHttpTransport(
            upstream.url, headers=entry.get("headers"), httpx_client_factory=http_client
        )
    else:
        target = {"mcpServers": {upstream.prefix: entry}}
    try:
        async with asyncio.timeout(timeout):
            async with Client(target) as client:
                tools = await client.list_tools()
    except Exception as exc:
        return {"ok": False, "error": _classify(exc, statuses)}
    router = ToolRouter((upstream,))
    counts = {"reads": 0, "writes": 0, "mapped": 0}
    inventory = []
    groups: dict[str, dict[str, Any]] = {}
    for tool in sorted(tools, key=lambda t: t.name):
        server, bare = router.resolve(upstream.name, tool.name)
        tool_mapping = (mappings or {}).get(server) if upstream.kind == "gateway" else mapping
        annotations = getattr(tool, "annotations", None)
        reserved = tool.name in RESERVED_TOOL_NAMES or bare in RESERVED_TOOL_NAMES
        if reserved:
            classification = "write-refused"
        elif tool_mapping is None:
            classification = "unreviewed"
        else:
            classification = "read" if classify(tool_mapping, bare, annotations) == READ else "write-refused"
        verdict = "reads" if classification == "read" else "writes"
        counts[verdict] += 1
        counts["mapped"] += int(tool_mapping is not None and bare in tool_mapping.tools)
        safe_name = scrub_known(tool.name)
        reviewable = (
            safe_name == tool.name and bool(tool.name)
            and len(tool.name) <= MAX_TOOL_NAME
            and tool.name.strip() == tool.name
            and all(ord(ch) >= 32 and ord(ch) != 127 for ch in tool.name)
            and not reserved
        )
        if upstream.kind == "gateway" and reviewable:
            route = next((r for r in upstream.routes if r.tool_name(tool.name) is not None), None)
            selector = route.as_dict() if route else (
                {"prefix": tool.name.split("_", 1)[0] + "_", "server": None}
                if "_" in tool.name else {"names": [tool.name], "server": None}
            )
            key = json.dumps(selector, sort_keys=True)
            if key in groups or len(groups) < MAX_INVENTORY:
                group = groups.setdefault(key, {**selector, "tools": 0, "reads": 0, "writes": 0})
                group["tools"] += 1
                group[verdict] += 1
        if len(inventory) < MAX_INVENTORY:
            inventory.append({
                "name": safe_name[:MAX_TOOL_NAME],
                "description": scrub_known(getattr(tool, "description", None) or "")[:MAX_TOOL_DESCRIPTION],
                "readOnlyHint": read_only_hint(annotations),
                "classification": classification,
                "reviewable": reviewable,
            })
    return {
        "ok": True,
        "tools": len(tools),
        **counts,
        "inventory": inventory,
        "inventory_truncated": len(tools) > MAX_INVENTORY,
        **({"groups": list(groups.values())} if upstream.kind == "gateway" else {}),
    }


class ConnectionsAPI:
    """Projection and write handlers. Never returns or logs a token value."""

    def __init__(
        self,
        *,
        live: LiveSession | None = None,
        store: SettingsStore | None = None,
        runtime: ProxyRuntime | None = None,
        test_timeout: float = TEST_TIMEOUT,
    ) -> None:
        if (live is None) != (store is None) or (live is None) == (runtime is None):
            raise ValueError("pass live and store (serve), or runtime (demo)")
        self.live = live
        self.store = store
        self._runtime = runtime
        self.test_timeout = test_timeout
        self.tests: dict[str, dict[str, Any]] = {}
        self._tested_sources: dict[str, tuple] = {}
        self._reviewed_pending: dict[str, int] = {}
        self.reader: Any = None  # the viewer's SnapshotReader, set by ViewerServer
        self.drafts = None
        if live is not None:
            live.on_swap.append(self._swap_reader)
            self.drafts = DraftMappings(self.current, store.path.parent, live.base.mappings_dir)
            live.front.add_middleware(LocalToolArgs({"draft_mapping": DRAFT_ARGS_ERROR}))

            @live.front.tool(name="draft_mapping", description=DRAFT_DESCRIPTION)
            async def draft_mapping(server: str, yaml_text: str | None = None) -> dict:
                async with live._lock:
                    return await self.drafts.call(server, yaml_text)

    @property
    def editable(self) -> bool:
        return self.store is not None

    def current(self) -> ProxyRuntime:
        return self.live.runtime if self.live is not None else self._runtime

    # -- projection (owner loop) ----------------------------------------------

    def _sources(self) -> list[dict[str, Any]]:
        if self.store is None:
            return [
                {
                    "name": u.name,
                    "enabled": True,
                    "url": u.url,
                    "command": list(u.command) if u.command else None,
                    "auth_type": "none",
                    "header_name": None,
                    "token_set": False,
                    "env_headers": [name for name, _ in u.headers],
                    "upstream_kind": u.kind,
                    "routes": [r.as_dict() for r in u.routes],
                }
                for u in self.current().settings.upstreams
            ]
        sources = []
        for row in self.store.rows():
            upstream = self.store.to_upstream(row)
            sources.append(
                {
                    "name": row["name"],
                    "enabled": bool(row["enabled"]),
                    "url": row["url"],
                    "command": list(upstream.command) if upstream.command else None,
                    "auth_type": row["auth_type"],
                    "header_name": row["header_name"],
                    "token_set": row["secret"] is not None,
                    "env_headers": [name for name, _ in upstream.headers],
                    "upstream_kind": upstream.kind,
                    "routes": [r.as_dict() for r in upstream.routes],
                }
            )
        return sources

    def projection(self) -> dict[str, Any]:
        runtime = self.current()
        mappings = runtime.mapper.mappings
        active = {u.name for u in runtime.settings.upstreams}
        connection_mode = self.store.connection_mode if self.store else runtime.settings.connection_mode
        by_name = {source["name"]: source for source in self._sources()}
        names = sorted(mappings.servers) + [
            name for name in by_name if name not in mappings.servers
        ]
        routed_via = {
            r["server"]: source["name"] for source in by_name.values()
            if connection_mode == "gateway" and source["upstream_kind"] == "gateway" and source["enabled"]
            for r in source["routes"]
        }
        tiles = []
        for name in names:
            source = by_name.get(name)
            mapping = mappings.servers.get(name)
            tile = {
                "name": name,
                "kind": "gateway" if source and source["upstream_kind"] == "gateway" else "mapped" if mapping else "other",
                "routed_via": routed_via.get(name),
                "mode_disabled": (
                    connection_mode == "direct" if source and source["upstream_kind"] == "gateway"
                    else name in routed_via
                ),
                "routes": [],
                "mapped_tools": len(mapping.tools) if mapping else 0,
                "reviewed_reads": (
                    len(mapping.read_tools) if mapping
                    else self._reviewed_pending.get(name, 0)
                ),
                "mapping_pending": name in self._reviewed_pending or bool(
                    self.drafts and name in self.drafts.applied_pending
                ),
                "drafts": self.drafts.projection(name) if self.drafts else [],
                "configured": source is not None,
                "enabled": False,
                "url": None,
                "command": None,
                "auth_type": "none",
                "header_name": None,
                "token_set": False,
                "env_headers": [],
                "active": name in active,
                "test": self.tests.get(name),
            }
            if source is not None:
                tile.update(source)
            tile["transport"] = "stdio" if tile["command"] else "http"
            tiles.append(tile)
        pending = (
            self.store is not None
            and (
                self.store.enabled_upstreams() != runtime.settings.upstreams
                or connection_mode != runtime.settings.connection_mode
                or bool(self._reviewed_pending)
                or bool(self.drafts and self.drafts.applied_pending)
            )
        )
        return {
            "mode": "live" if self.editable else "demo",
            "connection_mode": connection_mode,
            "active_connection_mode": runtime.settings.connection_mode,
            "editable": self.editable,
            "note": None if self.editable else DEMO_NOTE,
            "session_id": runtime.run_id,
            "pending": pending,
            "policy": "read-only",
            "mapped_servers": sorted(mappings.servers),
            "tiles": tiles,
        }

    # -- writes (owner loop) ----------------------------------------------------

    def _save(self, body: dict[str, Any]) -> dict[str, Any]:
        if "connection_mode" in body:
            if set(body) != {"connection_mode"}:
                raise SettingsError("save connection_mode separately from tile settings")
            self.store.save_mode(body["connection_mode"])
            return self.projection()
        name = body.get("name")
        if not isinstance(name, str) or not name:
            raise SettingsError("name is required")
        known = name in self.current().mapper.mappings.servers
        self.store.save(name, body, known=known, mapped_servers=self.current().mapper.mappings.servers)
        self.tests.pop(name, None)
        self._tested_sources.pop(name, None)
        return self.projection()

    async def _test(self, body: dict[str, Any]) -> dict[str, Any]:
        async with self.live._lock:
            name = body.get("name")
            row = self.store.row(name) if isinstance(name, str) else None
            if row is None or (row["url"] is None and row["command"] is None):
                raise SettingsError("save a URL for this server before testing it")
            mapping = self.current().mapper.mappings.servers.get(name)
            result = await probe(self.store.to_upstream(row), mapping, timeout=self.test_timeout,
                                 mappings=self.current().mapper.mappings.servers)
            current_row = self.store.row(name)
            if current_row is None or tuple(row) != tuple(current_row):
                raise SettingsError("settings changed during Test; Test this server again")
            self.tests[name] = result
            self._tested_sources[name] = tuple(row)
            return {"test": result, **self.projection()}

    async def _reviewed_reads(self, body: dict[str, Any]) -> dict[str, Any]:
        async with self.live._lock:
            name = body.get("name")
            if not isinstance(name, str) or NAME_RE.fullmatch(name) is None:
                raise SettingsError(
                    "name must be a valid lowercase prefix (1-32 letters, digits "
                    "or '-', starting with a letter)"
                )
            row = self.store.row(name)
            if row is not None and row["kind"] == "gateway":
                raise SettingsError("review gateway reads in the routed server's mapping")
            tested = self.tests.get(name)
            if (
                row is None or not tested or not tested.get("ok")
                or self._tested_sources.get(name) != tuple(row)
            ):
                raise SettingsError("Test this server before saving reviewed reads")
            selected = body.get("read_tools")
            confirmed = body.get("confirmed_reads", [])
            for field, names in (("read_tools", selected), ("confirmed_reads", confirmed)):
                if (
                    not isinstance(names, list) or len(names) > MAX_INVENTORY
                    or not all(isinstance(n, str) and len(n) <= MAX_TOOL_NAME for n in names)
                ):
                    raise SettingsError(f"{field} must be a bounded list of tool names")
            selected, confirmed = set(selected), set(confirmed)
            inventory = {t["name"]: t for t in tested["inventory"] if t["reviewable"]}
            if not selected <= inventory.keys():
                raise SettingsError("only tools in the last Test inventory may be reviewed")
            if not confirmed <= selected:
                raise SettingsError("confirmed reads must be selected tools")
            if any(
                inventory[n]["readOnlyHint"] is not True and n not in confirmed
                for n in selected
            ):
                raise SettingsError("confirm per tool: I reviewed that this tool only reads")
            directory = self.live.base.mappings_dir
            path = directory / f"{name}.yaml"
            try:
                if not directory.is_dir() or not os.access(directory, os.W_OK):
                    raise SettingsError(
                        "mappings directory is not writable; give the proxy "
                        "write access to that directory"
                    )
                existing = load_mappings(directory)
                if (
                    name in existing.servers or os.path.lexists(path)
                    or os.path.lexists(directory / f"{name}.yml")
                ):
                    raise SettingsError(
                        "existing mapping files cannot be edited on this page: "
                        "PyYAML cannot preserve comments; edit read_tools in the file manually"
                    )
                date = datetime.now(UTC).date().isoformat()
                text = f"# {date}: reviewed on the Connections page\n"
                if confirmed:
                    text += (
                        "# I reviewed that this tool only reads: "
                        + json.dumps(sorted(confirmed)) + "\n"
                    )
                text += yaml.safe_dump(
                    {"server": name, "read_tools": sorted(selected), "tools": {}},
                    sort_keys=False,
                )
                with tempfile.TemporaryDirectory() as staging:
                    candidate = Path(staging) / path.name
                    candidate.write_text(text, encoding="utf-8")
                    load_mappings(staging)
                temporary = None
                try:
                    fd, temporary = tempfile.mkstemp(prefix=".reviewed-reads-", dir=directory)
                    with os.fdopen(fd, "w", encoding="utf-8") as output:
                        output.write(text)
                        output.flush()
                        os.fchmod(output.fileno(), 0o644)
                        os.fsync(output.fileno())
                    # Publish atomically without overwriting a file created during validation.
                    os.link(temporary, path)
                finally:
                    if temporary is not None:
                        os.unlink(temporary)
            except MappingError:
                raise SettingsError("mapping validation failed; no mapping file was written") from None
            except OSError as exc:
                raise SettingsError(f"mapping file could not be written: {exc.strerror}") from None
            self._reviewed_pending[name] = len(selected)
            return self.projection()

    async def _draft_action(self, action: str, body: dict[str, Any]) -> dict[str, Any]:
        async with self.live._lock:
            name = body.get("name")
            try:
                self.drafts._server(name)
                getattr(self.drafts, action)(name, body.get("draft_id"))
            except (MappingError, ValueError, OSError) as exc:
                raise SettingsError(redact_text(str(exc))[:2000]) from None
            return self.projection()

    def _swap_reader(self, runtime: ProxyRuntime) -> None:
        if self.reader is not None:
            self.reader.runtime = runtime

    async def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        await self.live.reset(self.store.enabled_upstreams, load_connection_mode=lambda: self.store.connection_mode)
        self.tests.clear()
        self._tested_sources.clear()
        self._reviewed_pending.clear()
        self.drafts.applied_pending.clear()
        return self.projection()

    def handle(self, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Called on a viewer handler thread; runs the work on the owner loop."""
        if not self.editable:
            return 403, {"error": "the replay demo is read-only"}
        try:
            if path.endswith("/settings"):
                return 200, self.reader.call(lambda: self._save(body))
            if path.endswith("/test"):
                return 200, self.reader.call_async(
                    lambda: self._test(body), timeout=self.test_timeout + 10
                )
            if path == "/api/connections/reviewed-reads":
                return 200, self.reader.call_async(
                    lambda: self._reviewed_reads(body), timeout=DRAIN_TIMEOUT + 30
                )
            if path in {"/api/connections/drafts/approve", "/api/connections/drafts/discard"}:
                return 200, self.reader.call_async(
                    lambda: self._draft_action(path.rsplit("/", 1)[1], body),
                    timeout=DRAIN_TIMEOUT + 30,
                )
            if path.endswith("/apply"):
                return 200, self.reader.call_async(
                    lambda: self._apply(body), timeout=DRAIN_TIMEOUT + 30
                )
            if path == "/api/session/new":
                return 200, self.reader.call_async(
                    lambda: self.live.new_session(body.get("reason")),
                    timeout=DRAIN_TIMEOUT + 30,
                )
        except SettingsError as exc:
            # These messages name fields, upstreams and variables, never values.
            return 400, {"error": str(exc)}
        except Exception:
            return 500, {"error": "internal error"}
        return 404, {"error": "not found"}
