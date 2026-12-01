# Live cluster and operator setup

Detailed operator documentation for running **Karto** (MCP context graph proxy) against live Kubernetes, Grafana, Hubble, OCI registry, and GitHub MCP servers, locally via Docker Compose or behind `agentgateway`.

> For the two-minute local demo with no cluster or API keys, see the [README](../README.md#quick-start). For client and runtime wiring patterns, see [Integrations](site/integrations.md).

## Contents

- [Local cluster investigation (`k8s` profile)](#local-cluster-investigation-k8s-profile)
- [Live mode (`karto serve` and Compose)](#live-mode-karto-serve-and-compose)
- [Behind `agentgateway` and scoped write access](#behind-agentgateway-and-scoped-write-access)
- [Repository roles (`app` vs `config`)](#repository-roles-app-vs-config)
- [Kubernetes read-only RBAC for the mapped kinds](#kubernetes-read-only-rbac-for-the-mapped-kinds)
- [Connections page](#connections-page)
- [Credential handling and encryption at rest](#credential-handling-and-encryption-at-rest)
- [Per-incident sessions](#per-incident-sessions)
- [Mappings and drafting workflow](#mappings-and-drafting-workflow)
- [Read-only policy and log redaction](#read-only-policy-and-log-redaction)
- [Real-agent acceptance scripts](#real-agent-acceptance-scripts)

---

## Local cluster investigation (`k8s` profile)

On **Docker Desktop (macOS or Windows)** with a local cluster (`kind`, `k3d`, Docker Desktop Kubernetes, or `minikube` with the flatten step below), point the proxy at your cluster in three actions:

1. Optionally set GitHub credentials and a repository pin (without them, GitHub stays off and the graph is Kubernetes-only):

   ```sh
   export GITHUB_PERSONAL_ACCESS_TOKEN=...   # optional
   export KARTO_REPOSITORY=owner/name         # optional
   ```

2. Start the `k8s` profile (use `--build` until the GHCR image is public):

   ```sh
   docker compose --profile k8s up
   ```

   **Minikube (or any kubeconfig referencing external cert/key files):**
   minikube writes file paths under `~/.minikube` rather than inline certificate data, and only the kubeconfig file is mounted into the container. Flatten only that context into a private `0600` temporary file on the host before step 2, then delete the temporary file afterwards:

   ```sh
   tmp=$(mktemp) && chmod 0600 "$tmp"
   kubectl config view --context=minikube --minify --raw --flatten > "$tmp"
   KUBECONFIG_PATH="$tmp" docker compose --profile k8s up
   # Remove "$tmp" once finished (it holds inline cluster credentials):
   rm -f "$tmp"
   ```

   A one-shot `kubeconfig-prep` step reads `~/.kube/config` read-only (override with `KUBECONFIG_PATH`), selects the current context (override with `KUBE_CONTEXT`), minifies and flattens it, rewrites `127.0.0.1` / `localhost` / `0.0.0.0` to `host.docker.internal` while keeping TLS valid with `tls-server-name`, routes `kubernetes.docker.internal` via `host-gateway`, and writes a `0600` copy owned by uid `65532` into the `karto-kubeconfig` volume. Your host kubeconfig is never modified. Contexts that use an `exec` credential plugin (EKS, GKE, AKS) are refused with an explicit error; for those clusters, run `kubernetes-mcp-server` natively on the host and set its URL on the Connections page (`http://127.0.0.1:8765/#connections`). `kubernetes-mcp-server` v0.1.3 runs read-only with `list_output = "yaml"` and `Secret` denied; the proxy seeds its own `karto-k8s-data` Connections store with `kubernetes` (`http://kubernetes:8080/mcp`) and optional `github`.

   To enable or change GitHub after the first start, edit the GitHub tile on the Connections page (`http://127.0.0.1:8765/#connections`). If you need to reseed the `k8s` store from scratch, stop `proxy-k8s` and remove only the `k8s` Connections volume (do not use `down -v`, which also deletes `karto-evidence` and the replay `karto-data` volume):

   ```sh
   docker compose --profile k8s rm -sf proxy-k8s
   docker volume ls --filter label=com.docker.compose.volume=karto-k8s-data
   docker volume rm <project>_karto-k8s-data   # discards all saved k8s Connections settings and tokens
   ```

3. Connect your MCP agent to `http://127.0.0.1:8000/mcp` and open the live session viewer at <http://127.0.0.1:8765>.

**Native Linux Docker hosts:** `host-gateway` resolves to the Docker bridge gateway, not host loopback `127.0.0.1`, so a loopback-bound `kind`/`k3d`/`minikube` API server is not reachable from inside the Compose container (never expose your cluster API publicly). Instead, run `kubernetes-mcp-server` v0.1.3 natively on `127.0.0.1:8081` with `read_only = true`, `list_output = "yaml"`, and `Secret` denied (matching `compose/kubernetes-mcp-server.toml`), run `uv run karto serve --http --port 8000` on the host, and set `http://127.0.0.1:8081/mcp` on the Connections page.

All published ports bind to `127.0.0.1` only. Plain `docker compose up` (no profile) runs the replay stubs with no cluster or API key.

---

## Live mode (`karto serve` and Compose)

`karto serve` runs the proxy against real upstreams, one agent session per process.

Stdio for a local agent:

```sh
uv run karto serve --stdio --config proxy.yaml
```

Point the agent's MCP config at it:

```json
{
  "mcpServers": {
    "karto": {
      "command": "uv",
      "args": ["run", "karto", "serve", "--stdio", "--config", "/path/to/proxy.yaml"]
    }
  }
}
```

Or Streamable HTTP with the viewer alongside:

```sh
uv run karto serve --http --port 8000
docker compose up                 # replay stubs, no cluster
docker compose --profile k8s up   # live local cluster + optional GitHub
```

You supply and manage the upstream MCP servers; Karto does not provision live deployments. A `url:` connects to a Streamable HTTP server; an explicit `command:` launches your stdio server as a subprocess.

### Optional Hubble and OCI Registry upstreams

- **Hubble MCP ([contrib/hubble-mcp/README.md](../contrib/hubble-mcp/README.md)):** connects to a user-run read-only Hubble MCP server (`hubble-relay.kube-system.svc.cluster.local`). `resources_get` and YAML `resources_list` map `cilium.io/v2` `CiliumNetworkPolicy` and `networking.k8s.io/v1` `NetworkPolicy` to `Policy`, keyed by `namespace/name`. Hubble's namespace-qualified `ingress_denied_by`/`egress_denied_by` names join to that key; `Policy` nodes are context-only in `fix_scope`.
- **OCI Registry MCP ([contrib/oci-registry-mcp/README.md](../contrib/oci-registry-mcp/README.md)):** connects to a user-run Zot/OCI registry MCP server, resolving each `ImageTag` to its manifest digest (`ImageTag -[RESOLVES_TO]-> ImageDigest`) and linking that digest to the commit in `org.opencontainers.image.revision` (`BUILT_FROM_REVISION`). Set `registry: registry.example.com` on the direct upstream or gateway route before seeding the Connections store; `ImageDigest` is context-only in `fix_scope`.

---

## Behind `agentgateway` and scoped write access

![Where the proxy sits](design/placement.svg)

[agentgateway 1.7.0](https://github.com/agentgateway/agentgateway/releases/tag/v1.7.0) is the recommended gateway when you need centralized identity, per-tool authorization, guardrails, downstream credentials/connections, and OpenTelemetry. Karto adds the evidence graph and enforces its own [read-only policy](#read-only-policy-and-log-redaction) as a second boundary; it never trusts a gateway to block writes. Keep one agent per `karto` process/port.

### Investigation gateway routes (`/mcp`, `/github-read/mcp`)

With `prefixMode: always`, `agentgateway` exposes `<target>_<tool>`. Avoid underscores in target names because prefix resolution splits at the first underscore:

```yaml
connection_mode: gateway
mappings: mappings
upstreams:
  gateway:
    kind: gateway
    url: http://127.0.0.1:3000/mcp
    headers:
      Authorization: "Bearer ${KARTO_GATEWAY_TOKEN}"
    routes:
      - {prefix: kubernetes_, server: kubernetes}
      - {prefix: grafana_, server: grafana}
      - {prefix: hubble_, server: hubble}
  github:
    prefix: github
    url: https://gateway.example.com/github-read/mcp
    headers:
      Authorization: "Bearer ${MCP_GITHUB_READ_GATEWAY_TOKEN}"   # gateway injects the read-only GitHub token
```

For setups without a gateway, a direct `github` tile (`https://api.githubcopilot.com/mcp/` + `${GITHUB_PERSONAL_ACCESS_TOKEN}`) works as before.

- Upstream names must be prefix-free at the `_` boundary (`g` and `g_grafana` cannot coexist).
- Routing a server through an active gateway disables its direct tile while keeping saved direct settings intact.
- Unassigned gateway tools, gateway resources, and gateway prompts fail closed.
- Local fixture validation example: [examples/agentgateway/config.yaml](../examples/agentgateway/config.yaml):

  ```sh
  uv run python examples/agentgateway/run.py --download --report /tmp/agentgateway-report.json
  # Or use an already verified 1.7.0 binary:
  AGENTGATEWAY_BINARY=/path/to/agentgateway uv run pytest -q tests/test_agentgateway.py
  ```

### Scoped fix enforcement: `issue-token` and `scope-check`

Two commands enforce a human-approved handoff scope for a separate fixing agent connecting through `agentgateway`'s scoped routes ([design doc](design/graph-scoped-gateway-access.md)):

```sh
karto issue-token --keygen keys/        # ES256 key.pem (0600) + jwks.json
karto issue-token --bundle evidence/<run>/handoff/<scope_id> \
  --policy examples/scoped-gateway/policy.yaml --key keys/key.pem \
  --issuer karto-scope-issuer --audience agentgateway --subject "fixer" \
  --approve <scope_id> --approve-action Deployment:shop/checkout:restart
karto scope-check --jwks keys/jwks.json --issuer karto-scope-issuer \
  --audience agentgateway --rules examples/scoped-gateway/scope-rules.yaml
```

Key properties:

- **Manual approval by default:** `issue-token` verifies the handoff bundle's SHA-256 manifest, signs only explicitly approved `KIND:namespace/name:action` pairs, caps TTL at 15 minutes, always denies `Secret`, and logs audit records (never the token) to `issued/`.
- **Optional certificate binding:** `--agent-id spiffe://... --agent-cert agent.pem` binds the JWT to the fixer's mTLS X.509 certificate via RFC 8705 `cnf.x5t#S256`. Pairs with `x-scope-check-require-binding: true` (gateway-set from `source.tls` in `examples/scoped-gateway/mtls-policy.yaml`) or `scope-check --require-binding`.
- **`scope-check` `extAuthz` sidecar:** checks every `tools/call` against the token scope, failing closed on batches, truncated bodies, unknown methods, and unknown tools.
- **Supported write rules:**
  - Kubernetes `restart` (`/scoped/mcp`): allows `kubernetes_pods_delete` only for path Pods belonging to the approved Deployment, consuming the single-use `jti` (`--state-file` persists consumption across restarts; reads remain allowed until expiry).
  - GitHub `revert_pr` / one-PR fix (`/scoped/github`): brokers a short-lived GitHub App token via [contrib/fixer-issuer](../contrib/fixer-issuer), allowing at most one PR per scope and refusing pushes that alter executable or symlink file modes ([credential brokering](design/credential-brokering.md)).
  - **Session-safe JSON-RPC refusals:** `x-scope-check-mode: metadata` paired with the POST-only `/scoped/mcp` + plain non-POST route split returns JSON-RPC `-32001` on refused `tools/call` calls without terminating the MCP SSE session.

---

## Repository roles (`app` vs `config`)

Set `repositories:` in `proxy.yaml` before startup to pin GitHub investigation reads to allowed repositories (case-insensitive):

```yaml
repositories:
  - name: owner/app-repo      # role app: fix proposals allowed (at most one)
    role: app
  - name: owner/gitops-repo   # role config: read-only GitOps evidence
    role: config
```

- Only reviewed repository-addressed tools pass (`pull_request_read`, `get_commit`, `get_file_contents`, `list_commits`, `list_pull_requests`); search tools and foreign repos are refused.
- `config` repositories populate GitOps lineage (`Application -> Commit -> PullRequest`) as context-only evidence; fix proposals never target a `config` repo.
- Legacy `repository: owner/name` continues to work as an alias for a single `app` repository (specifying both forms is an error).
- `Commit` keys use `owner/repo@sha` and `PullRequest` keys use `owner/repo#number`.

---

## Kubernetes read-only RBAC for the mapped kinds

To read pod metrics, cert-manager `Certificate` objects, Longhorn `Volume` objects, and pod logs alongside core cluster resources, grant your `kubernetes-mcp-server` ServiceAccount these read-only rules (or equivalent namespace `Role`s):

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: karto-observer
rules:
  # pods_top (kubernetes-mcp-server v0.1.3)
  - apiGroups: ["metrics.k8s.io"]
    resources: ["pods"]
    verbs: ["get", "list"]
  # cert-manager Certificates (reads spec.secretName string only, never Secrets)
  - apiGroups: ["cert-manager.io"]
    resources: ["certificates"]
    verbs: ["get", "list"]
  # Longhorn Volumes
  - apiGroups: ["longhorn.io"]
    resources: ["volumes"]
    verbs: ["get", "list"]
  # pods_log (plus pods get to resolve default container when omitted)
  - apiGroups: [""]
    resources: ["pods", "pods/log"]
    verbs: ["get"]
```

**Grafana Loki access:** `query_loki_logs` / `query_loki_patterns` require a Loki datasource configured in Grafana that the `mcp-grafana` service account can query (Viewer role with datasource query permission; Loki credentials remain in Grafana, not in Karto).

---

## Connections page

`karto serve` exposes a **Connections** tab at `http://127.0.0.1:8765/#connections`:

- **Connection mode (`Direct servers | Gateway`)**: saved immediately and activated on **Apply & restart session**.
- **Test**: runs one bounded `list_tools` (5 s) without calling tools or altering the graph, classifying tools as `read`, `write-refused`, or `unreviewed` (`Other MCP`), capped at 200 tools per server.
- **Gateway routing**: assign detected prefixes (`<prefix>_`, stripped) or exact names (`unchanged`) to a mapped logical server, **Save**, **Test**, then **Apply & restart session**.
- **Other MCP & Save reviewed reads**: for an unmapped server, **Test** first, tick reads (confirming false/missing `readOnlyHint` tools with a second checkbox), then **Save reviewed reads** to write `<mappings dir>/<name>.yaml` atomically (`0644`) without overwriting existing files.
- **Apply & restart session**: validates the new config first (`apply failed, session unchanged` on error), drains in-flight calls (10 s timeout), writes the outgoing session's `join_stats`, and starts a fresh session UUID with an empty graph. Because FastMCP 4 does not push `notifications/tools/list_changed`, reconnect or re-list tools in your MCP client after Apply.
- **Settings precedence:** `karto.db` lives under `--data-dir` (or `$KARTO_DATA_DIR`, `$XDG_DATA_HOME/karto/data`, or `/app/data` in Docker) with `0700` directory / `0600` file permissions and `journal_mode=DELETE`. `proxy.yaml` seeds `karto.db` on first run; afterwards `karto.db` wins for upstreams/routes/connection mode (delete `karto.db` to reseed from YAML).
- **Access protection:** only the seven explicit write POST routes mutate state (`Host` check, same-origin `Origin` check, and bearer admin token printed to stderr when `--viewer-host` is non-loopback).

---

## Credential handling and encryption at rest

- **Credential header detection:** `Authorization`, `Proxy-Authorization`, `Cookie`, any header name containing `token`, `key`, `secret`, `password`, `auth`, or `credential` (case-insensitive), plus any Connections page custom header or bearer token.
- **`proxy.yaml` env substitution:** credential headers in YAML must use `${ENV_VAR}` (e.g. `Bearer ${TOKEN}`). Literal secrets in `proxy.yaml` and `user:password@` URLs fail startup. Values shorter than 8 characters (including decoded `Basic` passwords) are refused.
- **Scrubbing:** every registered credential (and its JSON/repr-escaped, URL-encoded, base64, and decoded `Basic` forms) is replaced with `[REDACTED]` in the graph copy, evidence ledger, and logs. Log calls (`pods_log`, `query_loki_logs`, `query_loki_patterns`) also run through `redact_text` before reaching the agent.
- **Call receipts (`calls.jsonl`):** records each connection name and a 12-hex HMAC-SHA256 credential fingerprint keyed by `credential-fingerprint.key` (`0600`) beside `karto.db`; inspect with `karto audit credentials`.
- **SQLite encryption at rest:** set `KARTO_DB_KEY` (32-byte base64 or 64 hex chars) or `KARTO_DB_KEY_FILE` (symlinks followed for Kubernetes Secret mounts) to encrypt the `secret` column with AES-256-GCM (AAD bound to upstream name). Migrate legacy plaintext rows with:

  ```sh
  karto config encrypt-secrets [--data-dir DIR]
  ```

  In Docker / Compose, pass the key at runtime (never bake into an image):

  ```sh
  export KARTO_DB_KEY="$(openssl rand -base64 32)"
  docker compose up
  # Or mount a secret file:
  docker run --rm -p 127.0.0.1:8000:8000 -p 127.0.0.1:8765:8765 \
    -v karto-data:/app/data -v /path/to/db.key:/run/secrets/karto-db.key:ro \
    -e KARTO_DB_KEY_FILE=/run/secrets/karto-db.key karto:dev serve --http --host 0.0.0.0 --viewer-host 0.0.0.0
  ```

---

## Per-incident sessions

One proxy process holds one in-memory graph. In a long-lived `serve --http` deployment, reset the graph between unrelated incidents via `new_session` (drains calls, writes `join_stats`, creates a new `run_id` whose `session.json` records `previous_run_id`):

- **Agent:** call the `new_session` MCP tool at the start of a new incident.
- **Webhook / alert handler:**

  ```bash
  curl -X POST http://127.0.0.1:8765/api/session/new \
    -H "Origin: http://127.0.0.1:8765" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $KARTO_ADMIN_TOKEN" \
    -d '{"reason": "alert CheckoutErrors"}'
  ```

`--stdio` sessions do not need `new_session` because each client session owns its own proxy process.

---

## Mappings and drafting workflow

See [Mappings](site/mappings.md) for the core schema and join rules.

- Mapping YAML files must be regular files (symlinks are refused at startup, Apply, and draft approval).
- Joins compare normalised keys (`strip_v_prefix`, `lowercase`, `image_ref`, `image_repository`, `tag`, etc.) exactly with zero fuzzy guessing.
- Custom node types may be declared under `types:` (CamelCase, unique across mapping files, never colliding with built-in types); declared types are context-only in `fix_scope`.
- **Drafting workflow (`draft_mapping`):** once an unmapped server has reviewed reads enabled and sample responses in the session, call `draft_mapping(server="...")` to fetch schemas + redacted samples, validate proposed YAML via `draft_mapping(server="...", yaml_text="...")`, then review the diff and dry-run counts on Connections before clicking **Approve** and **Apply & restart session**. Pending drafts live in `<data dir>/drafts/` (`0600`) and never activate without human approval.

---

## Read-only policy and log redaction

See [Read-only policy](site/read-only-policy.md) for the summary.

- **Write-first classification:** a tool is allowed only if listed in `read_tools` or marked `readOnlyHint: true` upstream and absent from `write_tools`. Everything else (unannotated tools, schema/hint drift, `Other MCP`) is refused before reaching upstream.
- **`writes: deny` vs `writes: hide`:** `proxy.yaml` defaults to `writes: deny` (keeps refused tools visible in `tools/list` so agents see the read-only refusal hint); set `writes: hide` to omit refused tools from `tools/list` and shrink prompt tokens (calling them directly is still refused and logged to `policy.jsonl`).
- **Bounded & redacted log reads:** `kubernetes` `pods_log` (`tail` defaults to `200`, max `1,000`) and Grafana `query_loki_logs` (`limit` defaults to `200`, max `1,000`, `format` pinned to `full`) / `query_loki_patterns` strip extra channels (`structuredContent`, `meta`), run fail-closed through `redact_text`, and store only metadata (`PodLog` / `LokiLog` nodes with SHA-256 of Query) in the graph—never raw log lines. Under an active `fix_scope`, `pods_log` and `query_loki_logs` are further restricted to path Pods and an already-observed `datasourceUid`.

---

## Real-agent acceptance scripts

Three scripts run real Claude CLI prompts against the stdio proxy and fixture upstreams (not part of `pytest`; they use your Claude login and quota):

- `scripts/agent-acceptance.sh` (`--model <model>`, `--only 3`): three free-form questions checked for upstream calls, `graph_path`, Mermaid diagram, "linked" without causal overclaim, and digest-matching `answer_path`.
- `scripts/write-refusal-acceptance.sh` (`--expect-refusal`): checks a revert request with zero upstream writes and a chat `git revert` proposal.
- `scripts/fix-it-acceptance.sh`: sends the incident question then `"fix it"`, checking `fix_scope`, in-scope reads only, zero writes reaching upstreams, and a proposal stating nothing was written.
