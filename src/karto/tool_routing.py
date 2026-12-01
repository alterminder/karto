from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable, Sequence

from fastmcp.server.transforms import Transform

if TYPE_CHECKING:
    from fastmcp.tools import Tool

    from .config import Upstream


@dataclass(frozen=True)
class GatewayRoute:
    server: str
    prefix: str | None = None
    names: tuple[str, ...] = ()
    registry: str | None = None

    def tool_name(self, name: str) -> str | None:
        if self.prefix is not None:
            if name.startswith(self.prefix) and len(name) > len(self.prefix):
                return name[len(self.prefix):]
        elif name in self.names:
            return name
        return None

    def as_dict(self) -> dict[str, Any]:
        selector = {"prefix": self.prefix} if self.prefix is not None else {"names": list(self.names)}
        out = {**selector, "server": self.server}
        if self.registry is not None:
            out["registry"] = self.registry
        return out


def parse_routes(raw: Any) -> tuple[GatewayRoute, ...]:
    from .mapper import normalize_registry_host

    if not isinstance(raw, list) or len(raw) > 200:
        raise ValueError("routes must be a list of at most 200 routes")
    routes = []
    prefixes: list[str] = []
    names: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or (set(item) - {"registry"}) not in (
            {"server", "prefix"}, {"server", "names"},
        ):
            raise ValueError("each route needs server and exactly one of prefix or names")
        server = item["server"]
        if not isinstance(server, str) or not server:
            raise ValueError("route server must be a mapped server name")
        registry_raw = item.get("registry")
        registry: str | None = None
        if registry_raw is not None:
            registry = normalize_registry_host(registry_raw)
            if registry is None:
                raise ValueError("route registry must be a valid OCI registry host[:port] or http(s) URL")
        if any(route.server == server and route.registry != registry for route in routes):
            raise ValueError("routes for one server must name the same registry")
        values = [item["prefix"]] if "prefix" in item else item["names"]
        if not isinstance(values, list) or not values or len(values) > 200 or not all(
            isinstance(v, str) and 0 < len(v) <= 128 and v.strip() == v
            and all(ord(c) >= 33 and ord(c) != 127 for c in v) for v in values
        ):
            raise ValueError("route selectors must be nonempty tool names or prefixes, at most 128 characters")
        if "prefix" in item:
            prefix = item["prefix"]
            if any(prefix.startswith(p) or p.startswith(prefix) for p in prefixes) or any(n.startswith(prefix) for n in names):
                raise ValueError("gateway route prefixes and exact names must not overlap")
            prefixes.append(prefix)
            routes.append(GatewayRoute(server, prefix=prefix, registry=registry))
        else:
            if len(set(values)) != len(values) or names.intersection(values) or any(n.startswith(p) for n in values for p in prefixes):
                raise ValueError("gateway route prefixes and exact names must not overlap or duplicate")
            names.update(values)
            routes.append(GatewayRoute(server, names=tuple(values), registry=registry))
    return tuple(routes)


def validate_upstream_names(names: Iterable[str]) -> None:
    names = tuple(names)
    if len(set(names)) != len(names) or any(
        other.startswith(name + "_") for name in names for other in names if name != other
    ):
        raise ValueError("upstream names must be unique and prefix-free before '_'")


def validate_upstreams(upstreams: Iterable[Upstream], mapped_servers: Iterable[str]) -> None:
    upstreams = tuple(upstreams)
    validate_upstream_names(u.name for u in upstreams)
    mapped = set(mapped_servers)
    direct = {u.name for u in upstreams if u.kind == "direct"}
    owners: dict[str, str] = {}
    for upstream in upstreams:
        if upstream.kind not in {"direct", "gateway"}:
            raise ValueError("upstream kind must be direct or gateway")
        if upstream.kind == "direct":
            if upstream.routes:
                raise ValueError("routes require kind: gateway")
            continue
        if upstream.command is not None or upstream.url is None:
            raise ValueError("a gateway needs a Streamable HTTP url, not a command")
        from .store import check_url

        check_url(upstream.url)
        parse_routes([r.as_dict() for r in upstream.routes])
        for route in upstream.routes:
            if route.server not in mapped:
                raise ValueError("each gateway route server must exist in mappings")
            if route.server in direct:
                raise ValueError("a gateway-routed server cannot also be a direct upstream")
            if route.server in owners and owners[route.server] != upstream.name:
                raise ValueError("a mapped server is already routed through another gateway")
            owners[route.server] = upstream.name


@dataclass(frozen=True)
class RegisteredTool:
    upstream: str
    original_name: str
    server: str | None
    tool: str
    gateway: str | None


class ToolRouter:
    def __init__(self, upstreams: Iterable[Upstream]):
        self.gateways = {u.prefix: u.routes for u in upstreams if u.kind == "gateway"}
        self.tools: dict[str, RegisteredTool] = {}

    def register(self, upstream: str, names: Iterable[str], namespace: str | None) -> None:
        entries = {}
        for name in names:
            server, tool = self.resolve(upstream, name)
            exposed = f"{namespace}_{name}" if namespace else name
            entries[exposed] = RegisteredTool(
                upstream, name, server, tool, upstream if upstream in self.gateways else None,
            )
        if any(name in self.tools and self.tools[name] != entry for name, entry in entries.items()):
            raise ValueError("upstream tool registrations must not overlap")
        # Keep ownership stable for calls in flight during an inventory refresh.
        self.tools.update(entries)

    def resolve(self, upstream: str, tool: str) -> tuple[str | None, str]:
        routes = self.gateways.get(upstream)
        if routes is None:
            return upstream, tool
        for route in routes:
            bare = route.tool_name(tool)
            if bare is not None:
                return route.server, bare
        return None, tool


class RegisterTools(Transform):
    def __init__(self, router: ToolRouter, upstream: str, namespace: str | None):
        self.router = router
        self.upstream = upstream
        self.namespace = namespace

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        self.router.register(self.upstream, (tool.name for tool in tools), self.namespace)
        return tools
