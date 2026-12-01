# Read-only Hubble MCP server

This MCP server reads network flows from Hubble Relay, so that Karto can link a dropped flow to the pods and the network policy involved. Karto doesn't bundle or deploy it. You run it yourself and add its address to Karto. Karto reads the policy objects themselves through the Kubernetes upstream.

## How it reads flows

The server runs one command: `hubble observe --server <relay> -o jsonpb`. The official Hubble CLI already handles Relay's gRPC, TLS and protobuf versions, so the server needs no gRPC code of its own.

- It passes arguments as separate strings, never through a shell.
- It exposes no other command, no port-forward, no Kubernetes access, no write tool, no resource and no prompt.
- It disables the CLI config file and port-forwarding.

The Dockerfile pins Hubble v1.20.4 and checks each download against its SHA-256 before it unpacks it. The image runs as uid and gid 10001.

## Run it

From a checkout, with Hubble v1.20.4 installed on the host:

```sh
uv sync
HUBBLE_RELAY=127.0.0.1:4245 uv run python contrib/hubble-mcp/server.py --stdio
```

Or over HTTP, at `/mcp`:

```sh
HUBBLE_RELAY=127.0.0.1:4245 MCP_HUBBLE_SERVER_TOKEN="$TOKEN" \
  uv run python contrib/hubble-mcp/server.py --http --host 127.0.0.1 --port 8083
```

Or in Docker:

```sh
docker build -t hubble-mcp:dev contrib/hubble-mcp
docker run --rm -p 127.0.0.1:8083:8083 \
  -e HUBBLE_RELAY=relay.example.com:4245 -e MCP_HUBBLE_SERVER_TOKEN \
  hubble-mcp:dev
```

Keep the token in your shell, never in an image or a committed file. Without a token, the HTTP server accepts any caller that can reach it. Keep it on loopback, or put it behind a trusted reverse proxy or a network policy. The server doesn't serve HTTPS itself, so send a bearer token over HTTPS only.

Stdio has no `Authorization` header. The server refuses to start in stdio mode while `MCP_HUBBLE_SERVER_TOKEN` is set, so that you don't assume a check that isn't there.

## Configuration

| Environment variable | Meaning |
| --- | --- |
| `HUBBLE_RELAY` | The Relay gRPC address. Default `127.0.0.1:4245`. A `tls://host:port` address also turns on TLS. |
| `HUBBLE_CLI` | The path of the `hubble` executable. Default `hubble`. |
| `HUBBLE_TLS` | `true` turns on TLS. Default `false`. |
| `HUBBLE_TLS_CA_CERT_FILES` | Comma-separated paths to PEM CA certificates. |
| `HUBBLE_TLS_CLIENT_CERT_FILE` | A PEM client certificate for mTLS. |
| `HUBBLE_TLS_CLIENT_KEY_FILE` | The PEM private key for that certificate. |
| `HUBBLE_TLS_SERVER_NAME` | The DNS name to expect in the server certificate, when you connect by IP. |
| `MCP_HUBBLE_SERVER_TOKEN` | Optional. When set, an HTTP request without this exact bearer token gets 401. An empty value is refused at startup. |

In Docker, uid 10001 must be able to read the certificate files. Mount them read-only. Never mount a kubeconfig. The server has no option to skip TLS verification.

```sh
HUBBLE_RELAY=tls://relay.example.com:4245 HUBBLE_TLS_CA_CERT_FILES=/certs/ca.pem \
  HUBBLE_TLS_CLIENT_CERT_FILE=/certs/client.pem HUBBLE_TLS_CLIENT_KEY_FILE=/certs/client-key.pem \
  HUBBLE_TLS_SERVER_NAME=relay.example.com \
  uv run python contrib/hubble-mcp/server.py --http
```

## Tools

The server has two tools, `flows_query` and `flows_summary`. Both are marked `readOnlyHint: true` and take the same filters:

| Filter | Meaning |
| --- | --- |
| `namespace` | Required. The source namespace. |
| `pod` | Optional. The exact source pod name. |
| `to_pod` | Optional. The exact destination pod name. |
| `to_namespace` | Optional. The destination namespace. Without it, `to_pod` uses the source namespace. |
| `verdict` | Optional. `FORWARDED`, `DROPPED`, `ERROR` or `AUDIT`. |
| `since` | How far back to look, such as `10m` or `1h30m`. Default `10m`, at most `24h`. |
| `limit` | How many flow records to read, from 1 to 1,000. Default 100. |

`flows_query` returns a list of flow records. Each record has the time, verdict, drop reason, event type, direction, and the source and destination namespace, pod, labels, port and protocol. DNS records also have the query name, response codes and query types. `ingress_denied_by` and `egress_denied_by` list the policies that denied the flow, but only when Cilium reports them. A `POLICY_DENIED` verdict alone doesn't name a policy.

An L7 proxy denial has no drop reason. A `DROPPED` record with `l7_type` and `dns_query` set is a DNS denial, not an L3 or L4 policy drop.

`flows_summary` groups the flows by source, destination, port, verdict, drop reason and DNS name. Each group has a count, the first and last time seen, and the denying policies. A count is the number of records in this response. It isn't a packet count or a running total, and Relay may keep less history than `since` asks for.

## Limits

- The server passes `--last <limit>` and `--since <duration>` to the CLI, never `--follow` or `--all`.
- It also caps the combined result itself, because Relay applies the limit per node.
- It reads at most 8 MiB of output, and 256 KiB per line. Each query has a 30-second deadline.
- It never returns the CLI's error output or a malformed payload to the caller.
- A successful query doesn't prove that every node answered.

## Connect it to Karto

Add the server as an upstream before the first `karto serve`, or add it on the Connections page:

```yaml
upstreams:
  hubble:
    prefix: hubble
    url: "http://127.0.0.1:8083/mcp"
    headers:
      Authorization: "Bearer ${MCP_HUBBLE_SERVER_TOKEN}"
```

For stdio, use `command: ["/path/to/venv/bin/python", "/path/to/karto/contrib/hubble-mcp/server.py", "--stdio"]`, and list the Relay and TLS variables in the upstream's `env`. Don't pass `MCP_HUBBLE_SERVER_TOKEN` to a stdio server.

`mappings/hubble.yaml` turns each `flows_summary` group into a `Flow` record. Each flow links to its exact source and destination pods. When Cilium names a policy with its namespace, the flow links through `DENIED_BY` to the matching `Policy` record from Kubernetes. Karto never guesses the namespace of a policy name that has none. `flows_query` is a reviewed read but creates no records. `Flow` and `Policy` records are context only in `fix_scope`: a fix never targets them.

## Try it offline

```sh
uv run python scripts/hubble-example.py
uv run python scripts/hubble-example.py --viewer --port 8766
uv run pytest -q tests/test_hubble_server.py tests/test_hubble_mapping.py
```

The example asks whether Cilium blocks traffic from checkout to payments. It replays three dropped flows from `shop/checkout-7f9c` to `shop/payments-9a1b:8080`, denied by `shop/deny-payments`. It shows the links to both pods and to the policy, and saves the answer paths with their digests. The tests use a fake Hubble CLI and need no cluster.
