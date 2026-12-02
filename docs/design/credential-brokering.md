# Credential brokering: what the agent never holds

Architecture reference for keeping upstream credentials out of agent and proxy contexts using `agentgateway`, `karto scope-check`, `contrib/fixer-issuer`, and certificate-bound scope JWTs.

Related: [Graph-scoped access through agentgateway](graph-scoped-gateway-access.md) · [Concept & roadmap](concept-and-roadmap.md)

## Pattern overview

The agent holds an identity, never a long-lived upstream credential. It calls tools through a gateway policy enforcement point (`agentgateway`), which verifies the caller's identity/JWT, authorizes the tool call, and injects short-lived or vault-backed upstream credentials on the outbound request (IETF CB4A Model A proxy gateway).

Where each layer fits in Karto:

| Security layer | How Karto enforces it |
| --- | --- |
| Agent holds no upstream tokens | `karto serve` attaches upstream tokens itself (`store.py`, `config.py`) or routes through `agentgateway`'s `/github-read/mcp`; the agent connects with none. |
| Per-tool & argument checks | `karto` refuses all write tools; on `/scoped/*`, `mcpAuthorization` plus `karto scope-check` check every `tools/call` argument against the digest-verified scope JWT. |
| Short TTL & single use | Scope JWTs cap lifetime at 900 s (leeway 0); Kubernetes Pod restarts consume `jti` on first write; GitHub fixes enforce durable one-PR state per scope. |
| Sender-constrained tokens | `karto issue-token --agent-id spiffe://... --agent-cert agent.pem` signs RFC 8705 `cnf.x5t#S256` into the JWT, bound to the fixer's mTLS X.509 client certificate. |
| Redaction & encryption at rest | Registered secrets and high-entropy tokens are scrubbed via `redact.py`; `karto.db` uses `0600` files in `0700` dirs and optional AES-256-GCM encryption via `KARTO_DB_KEY` / `KARTO_DB_KEY_FILE`. |
| Credential boundary audit | `calls.jsonl` records a 12-hex keyed HMAC-SHA256 credential fingerprint per outbound MCP call (`karto audit credentials`), or `none` when unauthenticated. |

## The audience rule and sidecar exception

- Scope JWTs carry `aud=agentgateway`, and `jwtAuth` strips `Authorization`, so upstream MCP servers never see the scope token.
- **Sidecar exception:** `agentgateway` forwards `x-scope-token: jwt.rawToken.unredacted()` to the loopback `scope-check` `extAuthz` sidecar (`127.0.0.1`), which is part of the enforcement point and must stay unreachable from outside the gateway pod.
- **Open gap (gateway `actorToken` SVID):** in `agentgateway` v1.7.0, `oauthTokenExchange.actorToken.source` only reads incoming request attributes (`header`, `queryParameter`, `cookie`, `expression`) and has no gateway workload-SVID variable; `privateKeyJwt` authenticates the gateway to `contrib/fixer-issuer` meanwhile.

## Sender-bound scope tokens (`cnf.x5t#S256`)

To prevent bearer-token replay if a scope JWT leaks:

- **Issuer:** `karto issue-token --agent-id spiffe://... --agent-cert agent.pem` computes the RFC 8705 §3.1 thumbprint `cnf: {"x5t#S256": base64url(sha256(DER(cert)))}` and verifies `--agent-id` matches the certificate's first `spiffe://` URI SAN.
- **Gateway (`examples/scoped-gateway/mtls-policy.yaml`):** mTLS listener (`tls.root`) sets `x-agent-spiffe-id: source.spiffeId` and `x-agent-client-cert: base64Encode(source.certificate)` inside `extAuthz.protocol.http.addRequestHeaders` (which overwrites any client-supplied copy before `transformations`).
- **Checker (`karto scope-check`):** when `cnf` is present — or when `x-scope-check-require-binding: "true"` or `--require-binding` is set — requires one valid framed PEM certificate whose SPIFFE URI SAN and SHA-256 thumbprint match the JWT, failing closed across all HTTP methods and metadata refusals.
- **Network containment:** pair mTLS + certificate binding with an egress `NetworkPolicy` so fixer workloads can reach only `agentgateway` and DNS.

## GitHub writes behind `agentgateway` (`/scoped/github`)

Fixing agents hold only a short-lived scope JWT; `agentgateway` exchanges it for a repository-scoped GitHub App installation token injected toward `github-mcp-server` v2.2.0 running in `http` mode with no stored PAT:

```text
fixing agent --scope JWT--> agentgateway /scoped/github
  1. jwtAuth           verify scope JWT (iss, aud=agentgateway, exp)
  2. extAuthz          scope-check: repo, branch, from_branch, canonical paths, cumulative cap, file modes, durable PR state
  3. mcpAuthorization  allowlist [get_file_contents, create_branch, push_files, create_pull_request]
  4. backendAuth       RFC 8693 exchange at contrib/fixer-issuer -> installation token
--Bearer installation token--> github-mcp-server (http mode) --> api.github.com
```

### Who holds what

| Component | Holds | Never holds |
| --- | --- | --- |
| Fixing agent | Scope JWT (<= 15 min) | Any GitHub credential |
| `agentgateway` | Client assertion key (`privateKeyJwt`) + cached exchange token | GitHub App private key |
| `scope-check` sidecar | JWKS, rules, optional read-only `KARTO_GITHUB_READ_TOKEN`, durable PR state | Write credentials |
| `contrib/fixer-issuer/` | GitHub App private key + gateway public key | Agent traffic |
| `github-mcp-server` | Nothing at rest (no PAT) | Stored token |
| `karto` proxy | Read-only gateway caller token (when `/github-read/mcp` is used) | Write credentials |

### Fixer issuer (`contrib/fixer-issuer/server.py`)

`POST /token` (reachable only from the gateway pod):

1. Authenticates `private_key_jwt` (`iss = sub = clientId`, `aud = token_url`), consuming `(client_id, jti)` through `exp + leeway` to block assertion replay.
2. Verifies `subject_token` against the scope JWKS (`iss=karto-scope-issuer`, `aud=agentgateway`, leeway 0). The scope must approve `revert_pr` on exactly one nonempty `repo`. The repository comes from the signed scope, never from tool arguments or OAuth `resource`. `scope-check` enforces the signed `base_branch` and `approved_paths`, not the issuer.
3. Mints a GitHub App installation token scoped to `[repo]` with `{contents: write, pull_requests: write}`.
4. Returns an RFC 8693 response (`Cache-Control: no-store`, `expires_in` capped at scope JWT `exp`), appends a fingerprint-only record to `issuance.jsonl` (`0600`), and durably tracks scheduled `DELETE /installation/token` revocation in `<issuance-stem>-revocations.json` (`0600`).

### Illustrative `/scoped/github` route

```yaml
routes:
  - matches: [{path: {pathPrefix: /scoped/github}}]
    policies:
      jwtAuth: {mode: strict, issuer: karto-scope-issuer, audiences: [agentgateway], jwks: {file: keys/jwks.json}}
      mcpAuthorization:
        rules:
          - 'has(jwt.scope_id) && mcp.tool.name in ["get_file_contents", "create_branch", "push_files", "create_pull_request"]'
      extAuthz:
        host: 127.0.0.1:8080
        protocol: {http: {addRequestHeaders: {x-scope-token: 'jwt.rawToken.unredacted()'}}}
        includeRequestBody: {maxRequestBytes: 65536}
        failureMode: deny
      backendAuth:
        oauthTokenExchange:
          host: fixer-issuer.karto.svc:8443   # set backendTLS for HTTPS
          path: /token
          clientAuth:
            method: privateKeyJwt
            clientId: agentgateway-fixer
            signingKey: {file: keys/gateway-key.pem}
            alg: RS256
            kid: gw-1
            assertionAudience: https://fixer-issuer.karto.svc:8443/token
          subjectToken:
            tokenType: urn:ietf:params:oauth:token-type:jwt
            source: {expression: 'jwt.rawToken.unredacted()'}
          cache: {maxEntries: 8192, defaultTtl: 30s}
```

### GitHub checker rules (`examples/scoped-gateway/github-scope-rules.yaml`)

| Tool | Enforcement |
| --- | --- |
| `get_file_contents` | Matches the single nonempty approved `repo`. |
| `create_branch` | Same repo; `branch == "fix/" + scope_id`; `from_branch` omitted only if default branch equals signed `base_branch`. |
| `push_files` | Same repo; `branch == "fix/" + scope_id` rooted at signed `base_branch`; canonical paths inside `approved_paths` (traversal, absolute paths, non-canonical forms such as `./x`, and `.github/` refused); cumulative 20-file cap across pushes; git trees check ensures every pushed path is plain `100644` (or new) at both `base_branch` and target head so executable (`100755`) / symlink (`120000`) files cannot lose modes; no PR opened yet. |
| `create_pull_request` | Same repo; `head == "fix/" + scope_id` -> `base == base_branch`; live `compare` diff validates ancestry (`behind_by == 0`), >= 1 commit ahead, changed files <= 20 and within `approved_paths`; gated by `flock`-locked `(run_id, scope_id, generation)` durable JSON state (`0600`). |
| Anything else | Hidden by `mcpAuthorization` and refused by `scope-check`. |

`create_or_update_file` is intentionally omitted because GitHub's Contents API hard-codes mode `100644`; reverts touching executable or symlink paths require human `git revert` outside the brokering route.

## GitHub reads behind `agentgateway` (`/github-read/mcp`)

To keep even read-only GitHub PATs out of `karto serve`, point the `github` upstream at `agentgateway`'s `/github-read/mcp` route (`examples/github-read/config.yaml`):

```text
karto serve --Bearer caller token--> agentgateway /github-read/mcp
  1. apiKey            verifies proxy caller token (not a GitHub credential)
  2. mcpAuthorization  allows only [get_file_contents, get_commit, list_commits, pull_request_read, list_pull_requests]
  3. urlRewrite        /github-read/mcp -> /mcp
  4. backendAuth       injects file-mounted fine-grained read-only GitHub token
--Bearer read-only GitHub token--> github-mcp-server (http mode, no PAT)
```

Karto's `repositories:` pin (`owner/app-repo`, `owner/gitops-config`) refuses foreign repositories before forwarding, and `calls.jsonl` records only the HMAC fingerprint of the gateway caller token (or `none` when unauthenticated), never the downstream GitHub credential.

## Sources

- `agentgateway` v1.7.0 schema and OAuth token exchange (`schema/config.json`, `crates/agentgateway/src/http/auth/oauth/`)
- IETF `draft-hartman-credential-broker-4-agents-00` and RFC 8693 / RFC 8705
- `github-mcp-server` `v2.2.0` (`repositories.go`, `pullrequests.go`, `pkg/http/middleware/token.go`)
