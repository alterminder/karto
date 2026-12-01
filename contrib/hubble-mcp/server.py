from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
import re
from calendar import timegm
from datetime import datetime
from typing import Annotated, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier
from pydantic import Field

Name = Annotated[str, Field(pattern=r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$", min_length=1, max_length=253)]
Namespace = Annotated[str, Field(pattern=r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$", min_length=1, max_length=63)]
Verdict = Literal["FORWARDED", "DROPPED", "ERROR", "AUDIT"]
Limit = Annotated[int, Field(ge=1, le=1000)]
QUERY_TIMEOUT = 30
MAX_OUTPUT = 8 * 1024 * 1024
MAX_LINE = 256 * 1024


class BearerToken(TokenVerifier):
    def __init__(self, expected: str):
        super().__init__()
        self.expected = expected.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token.encode(), self.expected):
            return None
        return AccessToken(token=token, client_id="hubble-reader", scopes=[])


def _field(value: dict, snake: str, camel: str, default=None):
    return value.get(snake, value.get(camel, default))


def _policies(flow: dict, direction: str) -> list[str]:
    names = []
    for policy in _field(flow, direction + "_denied_by", direction + "DeniedBy", []):
        name = policy.get("name", "")
        namespace = policy.get("namespace", "")
        if name:
            names.append(f"{namespace}/{name}" if namespace else name)
    return sorted(set(names))


def _bounded(values, kind: type, cap: int = 8) -> list:
    items = values if isinstance(values, list) else [values]
    return [item for item in items if isinstance(item, kind)][:cap]


def normalise_flow(flow: dict) -> dict:
    l4 = flow.get("l4", {})
    protocol = next((name for name in ("TCP", "UDP", "SCTP", "ICMPv4", "ICMPv6") if name in l4), "UNKNOWN")
    transport = l4.get(protocol, {})
    endpoints = {}
    for direction in ("source", "destination"):
        endpoint = flow.get(direction, {})
        endpoints[direction] = {
            "namespace": endpoint.get("namespace", ""),
            "pod": _field(endpoint, "pod_name", "podName", ""),
            "labels": endpoint.get("labels", []),
            "port": _field(transport, direction + "_port", direction + "Port", 0),
            "protocol": protocol,
        }
    l7 = flow.get("l7") or {}
    # ProtoJSON omits the default zero rcode on DNS responses; is_reply also
    # marks a reply observation (flow.proto), so decode the default back for
    # responses only, never for requests or denials.
    default_rcode = 0 if isinstance(l7.get("dns"), dict) and (l7.get("type") == "RESPONSE" or _field(flow, "is_reply", "isReply", None) is True) else []
    dns = l7.get("dns") or {}
    result = {
        "time": flow.get("time", ""),
        "verdict": flow.get("verdict", "UNKNOWN"),
        "drop_reason": _field(flow, "drop_reason", "dropReason", 0),
        "drop_reason_desc": _field(flow, "drop_reason_desc", "dropReasonDesc", ""),
        "event_type": (_field(flow, "event_type", "eventType", {}) or {}).get("type", 0),
        "is_reply": _field(flow, "is_reply", "isReply", None),
        "l7_type": l7.get("type", ""),
        "dns_query": str(dns.get("query", ""))[:253],
        "dns_rcodes": _bounded(dns.get("rcodes", dns.get("rcode", default_rcode)), int),
        "dns_qtypes": _bounded(dns.get("qtypes", []), str),
        "traffic_direction": _field(flow, "traffic_direction", "trafficDirection", "UNKNOWN"),
        **endpoints,
        "ingress_denied_by": _policies(flow, "ingress"),
        "egress_denied_by": _policies(flow, "egress"),
    }
    if flow.get("l7"):
        result["l7_summary"] = json.dumps(flow["l7"], ensure_ascii=False, separators=(",", ":"))[:2048]
    return result


def _flow_instant(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})", value)
    if match is None:
        raise ValueError("invalid RFC3339 flow time")
    whole, fraction, offset = match.groups()
    seconds = timegm(datetime.fromisoformat(whole + offset.replace("Z", "+00:00")).utctimetuple())
    return seconds, int((fraction or "0").ljust(9, "0"))


def summarise(flows: list[dict]) -> list[dict]:
    groups = {}
    for flow in flows:
        src, dst = flow["source"], flow["destination"]
        key = (src["namespace"], src["pod"], dst["namespace"], dst["pod"], dst["port"], flow["verdict"], flow["drop_reason_desc"], flow["dns_query"])
        if key not in groups:
            groups[key] = dict(zip(("src_namespace", "src_pod", "dst_namespace", "dst_pod", "port", "verdict", "drop_reason_desc", "dns_query"), key))
            # drop_reason_desc names the drop_reason code (flow.proto DropReason), so one code serves the group.
            groups[key].update(count=0, first_seen=flow["time"], last_seen=flow["time"], protocol=dst["protocol"], drop_reason=flow["drop_reason"], dns_rcodes=[], dns_qtypes=[], ingress_denied_by=[], egress_denied_by=[])
        group = groups[key]
        group["count"] += 1
        # RFC3339 fractions and offsets must compare as instants, not strings.
        instant = _flow_instant(flow["time"])
        for bound, compare in (("first_seen", min), ("last_seen", max)):
            previous = _flow_instant(group[bound])
            if compare(instant, previous) == instant:
                group[bound] = flow["time"]
        if group["protocol"] != dst["protocol"]:
            group["protocol"] = "MIXED"
        for field in ("dns_rcodes", "dns_qtypes"):
            group[field] = sorted(set(group[field]) | set(flow[field]))
        for direction in ("ingress_denied_by", "egress_denied_by"):
            group[direction] = sorted(set(group[direction]) | set(flow[direction]))
    return list(groups.values())


async def query(namespace: str, pod: str | None, to_pod: str | None, to_namespace: str | None, verdict: str | None, since: str, limit: int) -> list[dict]:
    parts = re.findall(r"(\d+(?:\.\d+)?)([smh])", since)
    if not parts or "".join(amount + unit for amount, unit in parts) != since:
        raise ToolError("since must be a positive duration such as 10m or 1h30m, at most 24h")
    seconds = sum(float(amount) * {"s": 1, "m": 60, "h": 3600}[unit] for amount, unit in parts)
    if not 0 < seconds <= 86400:
        raise ToolError("since must be a positive duration, at most 24h")
    args = [os.environ.get("HUBBLE_CLI", "hubble"), "observe", "--config", os.devnull, "--port-forward=false", "--server", os.environ.get("HUBBLE_RELAY", "127.0.0.1:4245"), "-o", "jsonpb", "--since", since, "--last", str(limit), "--from-namespace", namespace]
    if pod:
        args.extend(("--from-pod", f"{namespace}/{pod}"))
    if to_namespace:
        args.extend(("--to-namespace", to_namespace))
    if to_pod:
        args.extend(("--to-pod", f"{to_namespace or namespace}/{to_pod}"))
    if verdict:
        args.extend(("--verdict", verdict))
    if os.environ.get("HUBBLE_TLS", "false").lower() == "true":
        args.append("--tls")
    for env, flag in (("HUBBLE_TLS_CA_CERT_FILES", "--tls-ca-cert-files"), ("HUBBLE_TLS_CLIENT_CERT_FILE", "--tls-client-cert-file"), ("HUBBLE_TLS_CLIENT_KEY_FILE", "--tls-client-key-file"), ("HUBBLE_TLS_SERVER_NAME", "--tls-server-name")):
        if os.environ.get(env):
            args.extend((flag, os.environ[env]))
    env = {key: value for key, value in os.environ.items() if key != "MCP_HUBBLE_SERVER_TOKEN"}
    try:
        process = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env, limit=MAX_LINE)
    except OSError:
        raise ToolError("Hubble CLI could not start; check HUBBLE_CLI") from None

    async def collect():
        flows, size = [], 0
        while len(flows) < limit:
            line = await process.stdout.readline()
            if not line:
                break
            size += len(line)
            if size > MAX_OUTPUT:
                raise ToolError("Hubble output exceeded 8 MiB")
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("invalid envelope")
            if "flow" not in record:
                continue
            if not isinstance(record["flow"], dict):
                raise ValueError("invalid flow")
            flow = normalise_flow(record["flow"])
            source, destination = flow["source"], flow["destination"]
            if source["namespace"] != namespace or (pod and source["pod"] != pod):
                continue
            if to_namespace and destination["namespace"] != to_namespace:
                continue
            if to_pod and (destination["pod"] != to_pod or destination["namespace"] != (to_namespace or namespace)):
                continue
            if verdict and flow["verdict"] != verdict:
                continue
            _flow_instant(flow["time"])
            flows.append(flow)
        if len(flows) < limit and await process.wait() != 0:
            raise ToolError("Hubble observe failed; check relay address and TLS configuration")
        return flows

    try:
        return await asyncio.wait_for(collect(), timeout=QUERY_TIMEOUT)
    except asyncio.TimeoutError:
        raise ToolError("Hubble query timed out after 30 seconds") from None
    except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
        raise ToolError("Hubble returned malformed or oversized jsonpb output") from None
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


def create_server() -> FastMCP:
    token = os.environ.get("MCP_HUBBLE_SERVER_TOKEN")
    if token is not None and (not token.strip() or token != token.strip()):
        raise ValueError("MCP_HUBBLE_SERVER_TOKEN must be non-empty with no surrounding whitespace")
    mcp = FastMCP("hubble-read-only", auth=BearerToken(token) if token is not None else None)

    @mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True})
    async def flows_query(namespace: Namespace, pod: Name | None = None, to_pod: Name | None = None, to_namespace: Namespace | None = None, verdict: Verdict | None = None, since: str = "10m", limit: Limit = 100) -> list[dict]:
        """Read at most limit observed flows originating in namespace; pod selectors are exact names."""
        return await query(namespace, pod, to_pod, to_namespace, verdict, since, limit)

    @mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True})
    async def flows_summary(namespace: Namespace, pod: Name | None = None, to_pod: Name | None = None, to_namespace: Namespace | None = None, verdict: Verdict | None = None, since: str = "10m", limit: Limit = 100) -> list[dict]:
        """Aggregate at most limit observed flows by endpoints, destination port, verdict, drop reason and DNS query name; counts are bounded observations, not traffic totals."""
        return summarise(await query(namespace, pod, to_pod, to_namespace, verdict, since, limit))

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only Hubble MCP server")
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--http", action="store_true")
    transport.add_argument("--stdio", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8083)
    args = parser.parse_args()
    if not args.http and "MCP_HUBBLE_SERVER_TOKEN" in os.environ:
        parser.error("bearer authentication requires --http; stdio has no Authorization header")
    mcp = create_server()
    if args.http:
        mcp.run(transport="http", host=args.host, port=args.port, stateless_http=True, show_banner=False)
    else:
        mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
