# Graph-scoped access through agentgateway

Reference specification for isolating read-only investigation from short-lived, human-approved fixer tokens enforced at `agentgateway` via `karto issue-token` and `karto scope-check`.

Related: [Credential brokering](credential-brokering.md) · [Concept & roadmap](concept-and-roadmap.md) · [Run Karto against your cluster](../site/run-on-your-cluster.md)

## Idea

After an investigation, `fix_scope` freezes the verified answer path and derives candidate action targets (such as a Pod's Deployment or an app-role PullRequest). The investigating proxy stays read-only and restricts follow-up proposal reads. A separate token issuer and `extAuthz` sidecar enforce a narrow JWT scope at `agentgateway` for a separate fixing agent.

## How it works

1. `fix_scope` freezes the verified path; `handoff_bundle` writes `brief.md`, `path_NNNN.rl`, `mcp.json`, and `manifest.json`.
2. A person reviews the bundle and approves grants in `manual` mode (or via an approved `auto` policy).
3. `karto issue-token` verifies the bundle digests and signs `scope_id`, `resources`, and `actions` into an ES256 JWT (TTL capped at 900 s).
4. The fixing agent connects to `agentgateway` with that JWT.
5. `agentgateway` validates the JWT signature, checks coarse `mcpAuthorization` rules, and calls `karto scope-check` to validate every tool call's arguments against the token claims.

Gateway configuration stays static across incidents; only the short-lived token changes per scope. Every allow and refusal decision is logged.

## Boundaries

- **The proxy stays read-only.** It freezes scope candidates and never signs tokens or holds write credentials.
- **A path is a link, not a cause.** Scope means "resources observed in the verified path," never automatic permission to mutate them.

## Where the argument check runs

`agentgateway` v1.7.0 authorization CEL rules inspect caller identity and tool name, not tool arguments:

| Option | Design | Trade-off |
| --- | --- | --- |
| **Sidecar checker (implemented)** | `karto scope-check` runs over HTTP on `127.0.0.1` inside the `agentgateway` pod as `extAuthz`. | One Deployment, uniform argument checks across Kubernetes and GitHub tools, single-use `jti` tracking. |
| Kubernetes RBAC per incident | Temporary per-scope `Role` + token exchange inside `kubernetes-mcp-server`. | Kubernetes-only; `create` verbs cannot easily constrain names; useful later as defense-in-depth. |

The gateway forwards `jwt.rawToken.unredacted()` to `scope-check` over loopback. The sidecar stays unexposed outside the pod and independently re-verifies the JWT signature and claims.

## Action targets derived from the frozen path

When `fix_scope` freezes a found path, `action_targets.derive` emits deterministic, deduplicated candidates (`kind`, `api_version`, `namespace`, `name`, `actions`, `from`, `derivation`):

| Path record | Target | Derived candidate actions |
| --- | --- | --- |
| Pod owned by ReplicaSet ending `-<template_hash>` | `apps/v1` Deployment (suffix stripped, same namespace) | `restart`, `scale` |
| Pod with any other owner shape | Recorded owner kind/name as-is | None (never guessed) |
| Pod with no owner | None | — |
| `Application` (`argoproj.io/v1alpha1`) | Itself | `sync` |
| `Stage` (`kargo.akuity.io/v1alpha1`) | Itself (+ current `Freight` name if present) | `promote` |
| App-role `Commit` / `PullRequest` | Itself | `revert_pr` (manual human review only) |
| Config-role `Commit` / `PullRequest`, `Alert`, `Event`, `ImageTag`, `ImageDigest`, metrics, `Certificate`, `Volume`, `PVC`, `Flow`, `Policy`, `Freight` | Context / evidence only | — |

Executable gateway rules currently exist for Deployment `restart` (`/scoped/mcp`) and GitHub `revert_pr` / one-PR fixes (`/scoped/github`).

## Token issuer and sidecar checker

Both CLI commands are read-only toward upstream clusters and APIs:

```sh
karto issue-token --keygen keys/          # key.pem (0600) + jwks.json, ES256
karto issue-token --bundle <dir> --policy policy.yaml --key keys/key.pem \
  --issuer karto-scope-issuer --audience agentgateway --subject "fixer" \
  [--approve <scope_id> --approve-action Deployment:shop/checkout:restart] \
  [--agent-id spiffe://example.com/ns/fixers/sa/fixer --agent-cert agent.pem] \
  [--audit-dir <dir>]
karto scope-check --jwks keys/jwks.json --issuer karto-scope-issuer \
  --audience agentgateway --rules scope-rules.yaml --port 8080 \
  [--state-file used-jtis] [--require-binding] [--log-level INFO]
```

### Token claims

Defined in `src/karto/scope_issuer.py`:

| Claim | Meaning |
| --- | --- |
| `iss`, `aud`, `sub` | Issuer, audience, and operator-supplied subject label |
| `iat`, `exp` | Issued-at and expiration timestamps (lifetime capped at 900 s) |
| `jti` | Random UUIDv4 per token (consumed on single-use write) |
| `scope_id`, `run_id`, `generation` | Frozen scope ID, investigation run ID and scope generation from the verified bundle |
| `bundle_digest` | SHA-256 of `manifest.json` bytes |
| `mode` | `manual` or `auto` |
| `resources` | Deduplicated `{kind, api_version, namespace, name}` list readable by the token |
| `actions` | Approved `{kind, api_version, namespace, name, actions: [...]}` targets only. Deployment `restart` entries carry `pods` (`namespace/name` path Pods eligible for delete). `Commit` and `PullRequest` entries carry `repo`, and an approved `revert_pr` also carries `base_branch` and `approved_paths` |
| `cnf` | Optional `--agent-id` + `--agent-cert` binding: `{"x5t#S256": base64url(sha256(DER))}` requiring first SPIFFE URI SAN match |

The `kid` header is the RFC 7638 JWK thumbprint so the issuer and JWKS agree without shared state.

### Approval modes and issuing

`karto issue-token` verifies every file digest in `handoff_bundle` with `O_NOFOLLOW` reads before reading `action_targets` from `manifest.json` (never from `brief.md` prose). `Secret` is always denied in both modes.

- **`manual`:** passes `--approve <scope_id>` and explicit `--approve-action KIND:namespace/name:action` (or `KIND:name:action` for non-namespaced resources such as `PullRequest:42:revert_pr`) flags. Prints the summary to stderr and the signed JWT to stdout.
- **`auto`:** verifies every namespaced resource fits `auto.namespaces`, total count <= `max_resources`, and `Secret` is absent; intersects non-human-review target actions with `auto.actions` (empty `auto.actions` produces reads-only `actions: []`; `revert_pr` is never auto-granted).
- **Audit log:** writes one `0600` JSON record (never the token) into `issued/` beside the bundle.

### The sidecar checker (`karto scope-check`)

`scope-check` verifies the ES256 signature, issuer, audience, zero leeway, and all required claims on `x-scope-token`, failing closed on errors:

- **Certificate binding (`cnf`):** when `cnf` is present — or when `x-scope-check-require-binding: true` / `--require-binding` is set — `x-agent-spiffe-id` and `x-agent-client-cert` must carry a single PEM certificate whose SPIFFE URI SAN and SHA-256 thumbprint match the claim (`examples/scoped-gateway/mtls-policy.yaml`).
- **Fail-closed JSON-RPC & HTTP protocol rules:** one JSON-RPC object per POST (no batches or truncated/oversized bodies); only `initialize`, `ping`, `tools/list`, `server/discover`, and `notifications/*` bypass resource matching; GET (SSE stream) and DELETE (session teardown) require a valid token and zero request body (`Content-Length: 0`, no `Transfer-Encoding`); all other HTTP methods are refused.
- **Metadata refusal mode (`x-scope-check-mode: metadata`):** allows `extAuthz` on POST `/scoped/mcp` routes to return HTTP 200 JSON-RPC `-32001` error payloads (`{"allow": false, "denyBody": "..."}`) for refused `tools/call` calls so Streamable-HTTP client sessions stay open, while invalid tokens, batches, and malformed requests still fail closed with HTTP 403.
- **Tool argument matching (`examples/scoped-gateway/scope-rules.yaml`):** matches prefixed tool arguments (`namespace`, optional `name`) against `resources` and `actions` (rules without `name_arg` permit namespace-scoped reads only when the token holds at least one resource in that namespace).

### agentgateway configuration (v1.7.0, sidecar)

Because `extAuthz` HTTP response `metadata` CEL expressions trigger response-body buffering in `agentgateway` v1.7.0 (which would stall long-lived `GET` SSE streams), `/scoped/mcp` uses a **POST-only** metadata route paired with a plain fail-closed non-POST route backed by one shared named MCP backend so session state stays consistent:

```yaml
      - gateways: [karto]
        matches:
          - path:
              pathPrefix: /scoped/mcp
            method: POST
        policies:
          jwtAuth:
            mode: strict
            issuer: karto-scope-issuer
            audiences: [agentgateway-scoped]
            jwks:
              file: /etc/scope/jwks.json
          mcpAuthorization:
            rules:
              - 'mcp.tool.target == "kubernetes" && mcp.tool.name in ["pods_get", "pods_list_in_namespace", "events_list", "pods_delete"]'
          extAuthz:
            host: 127.0.0.1:8085
            protocol:
              http:
                addRequestHeaders:
                  x-scope-token: 'jwt.rawToken.unredacted()'
                  x-scope-check-mode: '"metadata"'
                metadata:
                  allow: 'json(response.body).allow'
                  denyBody: 'json(response.body).denyBody'
            includeRequestBody:
              maxRequestBytes: 65536
            failureMode: deny
          requestHeaderModifier:
            remove: [x-scope-check-mode]
          directResponse:
            conditional:
              - condition: 'has(extauthz.allow) && type(extauthz.allow) == bool && extauthz.allow == false && has(extauthz.denyBody) && type(extauthz.denyBody) == string && extauthz.denyBody != ""'
                status: 200
                headers:
                  content-type: '"application/json"'
                bodyExpression: 'extauthz.denyBody'
              - condition: '!(has(extauthz.allow) && type(extauthz.allow) == bool && extauthz.allow == true)'
                status: 403
                body: forbidden
        backends:
          - backend: scoped-mcp
      - gateways: [karto]
        matches:
          - path:
              pathPrefix: /scoped/mcp
        policies:
          jwtAuth:
            mode: strict
            issuer: karto-scope-issuer
            audiences: [agentgateway-scoped]
            jwks:
              file: /etc/scope/jwks.json
          mcpAuthorization:
            rules:
              - 'mcp.tool.target == "kubernetes" && mcp.tool.name in ["pods_get", "pods_list_in_namespace", "events_list", "pods_delete"]'
          extAuthz:
            host: 127.0.0.1:8085
            protocol:
              http:
                addRequestHeaders:
                  x-scope-token: 'jwt.rawToken.unredacted()'
            includeRequestBody:
              maxRequestBytes: 65536
            failureMode: deny
          requestHeaderModifier:
            remove: [x-scope-check-mode]
        backends:
          - backend: scoped-mcp

    backends:
      - name: scoped-mcp
        mcp:
          prefixMode: always
          failureMode: failClosed
          targets:
            - name: kubernetes
              mcp:
                host: http://kubernetes-mcp-writer.app.svc.cluster.local:8081/mcp
              policies:
                backendAuth:
                  key:
                    value:
                      file: /var/run/mcp-tokens/kubernetes-writer
                    location:
                      header:
                        name: Authorization
                        prefix: "Bearer "
```

## Scoped pod restart write rule

One Kubernetes write tool is permitted on `/scoped/mcp`: `kubernetes_pods_delete` (`namespace`, `name`), strictly as the **restart** action deleting a path Pod linked to an approved Deployment:

- Only same-namespace path Pods listed in the token's Deployment `actions[].pods` claim are eligible.
- **Single-use per `jti`:** the first permitted write consumes the `jti` (stored in memory plus optional `--state-file`, mode `0600`, failing closed if the state file cannot be read/written or has wider permissions); subsequent writes are refused while reads remain permitted until `exp`.

## Post-action health check (`action_check`)

After a scoped Deployment pod restart, the read-only proxy tool `action_check` checks recovery for the active `fix_scope` without performing writes or retries:

- Takes optional `scope_id` and `action_time` (ISO-8601 restart timestamp; missing `action_time` returns `unknown` without querying upstreams).
- Uses checker-private scoped reads (`pods_list_in_namespace` filtered by frozen `pod-template-hash`, `events_list` for the replacement Pod, plus Grafana alert state when an `Alert` is on the path) with a bounded settle wait (up to 45 s across 5 attempts).
- Evaluates `new_pod_exists`, `containers_ready` (including native `restartPolicy: Always` sidecars), `restart_count`, `no_failure_events`, and `alert_state:<rule_uid>`; missing/stale data yields `unknown`, never `pass`.
- Writes `action_check_NNNN.json` (`0600`) and appends a digest-verified `action_check` record to `policy.jsonl` and `handoff/<scope_id>/action_checks.jsonl` without invalidating existing `manifest.json` digests.
