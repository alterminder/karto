# Read-only Hubble MCP server

A separate, user-run upstream for Hubble Relay. **The context graph proxy does not bundle, provision or deploy this server.** Run it yourself, then connect the proxy to its address. Kubernetes/Cilium policy objects are read through the Kubernetes upstream and mapped to Policy nodes. Your own cluster deployment manifests live in `owner/gitops-config`, not in this server.

## Why the CLI

This server only invokes `hubble observe --server <relay> -o jsonpb`. The official CLI already handles Relay's gRPC, TLS and protobuf versions, so Python needs no generated protobuf bindings or new gRPC dependency. Subprocess arguments are separate strings, never shell text. No arbitrary command, port-forward, Kubernetes access, write tool, resource or prompt is exposed. The CLI config file is disabled and port-forward is explicitly false.

The Dockerfile pins **Hubble v1.20.4**, the latest stable [GitHub release](https://github.com/cilium/hubble/releases/tag/v1.20.4), checked 20 Nov 2026. It verifies each downloaded Linux archive against a hard-coded SHA-256 from that release before extraction (amd64 `78ed68bd56d244bf2691ae4ba186d78e87e6814df58573d6de6089d0e5d7ddd8`, arm64 `cccecf20e204c0bcbb2635c5efc9672fea0e33a58d01f04e94324caddb572250`). The image uses non-root uid/gid 10001, the repository's Python 3.15.2-slim baseline and FastMCP 4.2.6 (latest stable, non-yanked on PyPI, checked 28 Nov 2026). A checkout reuses the existing locked FastMCP dependency.

## Run

Install Hubble v1.20.4 on the host for a local checkout. From the repository root:

```sh
uv sync
HUBBLE_RELAY=127.0.0.1:4245 uv run python contrib/hubble-mcp/server.py --stdio
HUBBLE_RELAY=127.0.0.1:4245 MCP_HUBBLE_SERVER_TOKEN="$TOKEN" \
  uv run python contrib/hubble-mcp/server.py --http --host 127.0.0.1 --port 8083
```

HTTP serves Streamable HTTP at `/mcp`. Stdio is the default; diagnostics stay on stderr. Stdio has no HTTP Authorization header, so starting stdio with `MCP_HUBBLE_SERVER_TOKEN` set is refused rather than silently bypassing auth. Use OS process access for stdio.

```sh
docker build -t hubble-mcp:dev contrib/hubble-mcp
docker run --rm -p 127.0.0.1:8083:8083 \
  -e HUBBLE_RELAY=relay.example:4245 -e MCP_HUBBLE_SERVER_TOKEN \
  hubble-mcp:dev
```

Set the token in your shell before `docker run`; do not put it in an image or committed file. Without a token, HTTP allows any reachable caller. Keep the loopback bind or restrict access through a trusted reverse proxy/network policy. Bearer tokens require HTTPS outside a trusted local connection; this process does not terminate HTTPS itself.

## Configuration

| Environment variable | Meaning |
| --- | --- |
| `HUBBLE_RELAY` | Relay gRPC address, default `127.0.0.1:4245`; `tls://host:port` also enables CLI TLS |
| `HUBBLE_CLI` | CLI executable path, default `hubble` |
| `HUBBLE_TLS` | `true` enables TLS (default false, unless address uses `tls://`) |
| `HUBBLE_TLS_CA_CERT_FILES` | Comma-separated paths to PEM CA certificates |
| `HUBBLE_TLS_CLIENT_CERT_FILE` | PEM client certificate for mTLS |
| `HUBBLE_TLS_CLIENT_KEY_FILE` | PEM client private key for mTLS |
| `HUBBLE_TLS_SERVER_NAME` | Expected certificate DNS name, for connecting by IP |
| `MCP_HUBBLE_SERVER_TOKEN` | Optional exact bearer token; when set, missing/wrong HTTP credentials return 401; empty/whitespace tokens are rejected at startup |

CA/cert/key files must be readable by uid 10001 in Docker; mount them read-only and never mount a kubeconfig. There is deliberately no TLS verification bypass. Example relay-side TLS:

```sh
HUBBLE_RELAY=tls://relay.example:4245 HUBBLE_TLS_CA_CERT_FILES=/certs/ca.pem \
  HUBBLE_TLS_CLIENT_CERT_FILE=/certs/client.pem HUBBLE_TLS_CLIENT_KEY_FILE=/certs/client-key.pem \
  HUBBLE_TLS_SERVER_NAME=relay.example \
  uv run python contrib/hubble-mcp/server.py --http
```

## Tools and limits

Both `flows_query` and `flows_summary` have `readOnlyHint: true` and the same filters:

- `namespace` is required and means **source namespace** (`--from-namespace`).
- Optional `pod` is an exact source pod name, not a namespace/name or prefix.
- Optional `to_pod` is an exact destination pod name. `to_namespace` selects the destination namespace; without it, `to_pod` uses the source namespace.
- Optional `verdict`: `FORWARDED`, `DROPPED`, `ERROR`, `AUDIT`.
- `since`: positive relative duration, default `10m`, at most `24h`; compound durations such as `1h30m` work.
- `limit`: default 100, 1–1000 **observed flow records**, not summary groups.

The CLI receives `--last <limit>` and `--since <duration>`, never `--follow` or `--all`. Relay may return a per-node limit, so the server also caps the combined result locally, checks exact pod names (the CLI uses prefixes), limits decoded input to 8 MiB/256 KiB per line, and enforces a 30-second deadline. The subprocess is reaped on completion, cancellation, timeout or errors. CLI stderr and malformed payloads are not echoed to callers. Relay node-status notices are skipped; query success is not a guarantee that every node was reachable.

`flows_query` returns a bounded JSON list. Each record has `time`, `verdict`, `drop_reason_desc`, `drop_reason` (numeric code), `event_type` (Cilium monitor message type, e.g. 1 drop, 129 access log), `is_reply`, `l7_type`, `traffic_direction`, source/destination namespace, pod, labels, port and protocol. DNS records add `dns_query`, `dns_rcodes` and `dns_qtypes`; optional `l7_summary` is capped at 2048 characters. An L7 proxy denial carries no drop reason on the wire (`DROP_REASON_UNKNOWN` is omitted as a proto3 default): a `DROPPED` row with `l7_type` and `dns_query` set is an L7 DNS denial, not an L3/L4 policy drop. `ingress_denied_by` and `egress_denied_by` contain sorted policy names qualified by namespace when Cilium supplies it. They are empty if unavailable: **POLICY_DENIED does not prove a named policy unless Cilium reports one**.

`flows_summary` groups by source namespace/pod, destination namespace/pod, destination port, verdict, drop reason and, when present, DNS query name, so dropped DNS for one name is one row. It returns `count`, `first_seen`, `last_seen`, `protocol` (MIXED if necessary), the union of reported denying policy names and the union of DNS rcodes/qtypes. Counts are observed records in this bounded response, not packet counts, complete traffic totals or cumulative counters; Relay retention can be shorter than `since`. Re-reading replaces a graph observation; counts are not added across calls.

## Connect to the proxy

The shipped `mappings/hubble.yaml` maps only summaries into `Flow` context nodes, carrying the drop reason and DNS query name when Cilium reports them. Each flow joins to its exact source and destination Pod using `FROM_POD` and `TO_POD`. The graph's source time is `last_seen`; a dropped-flow viewer card says **last dropped 10:12**. Raw queries are reviewed reads but do not create graph nodes. Reported namespace-qualified denial names fan out through `DENIED_BY` to matching Policy nodes captured by Kubernetes `resources_get`/`resources_list`. Unqualified names are never assigned a namespace; unavailable names or unread objects create no policy link. Flow and Policy are context-only in `fix_scope`, never permission to change homelab configuration.

The homelab server is deployed, and flow summaries were read through agentgateway
on 18 Nov. This is a dated integration check, not a claim about current traffic.
For a direct HTTP upstream, add to your proxy config before its first
Connections-store seed, or use the Hubble tile for an existing store:

```yaml
upstreams:
  hubble:
    prefix: hubble
    url: "http://127.0.0.1:8083/mcp"
    headers:
      Authorization: "Bearer ${MCP_HUBBLE_SERVER_TOKEN}"
```

For stdio use `command: ["/path/to/venv/bin/python", "/path/to/repo/contrib/hubble-mcp/server.py", "--stdio"]` and explicitly list the relay/TLS variable names in that upstream's `env`. Do not forward `MCP_HUBBLE_SERVER_TOKEN` to stdio.

## Offline replay and tests

```sh
uv run python scripts/hubble-example.py
uv run python scripts/hubble-example.py --viewer --port 8766
uv run pytest -q tests/test_hubble_server.py tests/test_hubble_mapping.py
```

The separate example asks whether Cilium blocks checkout to payments; the standard three-question demo and frozen evaluation identities are unchanged. It records three provisional drops `shop/checkout-7f9c → shop/payments-9a1b:8080`, `POLICY_DENIED`, reported as denied by `shop/deny-payments`, last seen at 10:12. It shows both endpoint joins and a path to a provisional CiliumNetworkPolicy selecting checkout with an explicit egress deny to payments, writes digest-backed answer paths, and makes no claim about current cluster state. Tests use a fake CLI, stdio and HTTP MCP transports plus the real mapper/graph/viewer; pytest needs no cluster.
