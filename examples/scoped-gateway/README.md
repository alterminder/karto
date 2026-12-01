# Spike: graph-scoped access through agentgateway

Read-only check of the idea in [graph-scoped-gateway-access.md](../../docs/graph-scoped-gateway-access.md).

```sh
python examples/scoped-gateway/spike.py \
  --binary <agentgateway v1.7.0 binary> \
  --path-file ~/.local/share/mcgp/evidence/<run>/path_0001.rl
```

It starts a stub MCP server with `pods_get`, a local agentgateway with `jwtAuth` (local JWKS), a coarse `mcpAuthorization` rule and an `extAuthz` scope checker, then signs a 30-minute token whose `pods` claim lists the Pods of the saved answer path. Exit code 0 means every case behaved as expected: the in-scope pod is allowed; a pod outside the path, no token, an expired token, a token without the `incident` claim and a JSON-RPC batch are refused. It creates local temporary files but makes no upstream writes. Its 30-minute spike token is historical; the product issuer caps tokens at 15 minutes.

The spike is now productized as `karto issue-token` and `karto scope-check` (step 2): `policy.yaml` is the example approval policy and `scope-rules.yaml` the default tool rules for the checker. Step 3 adds the one write action — `kubernetes_pods_delete` as the single-use pod restart, granted only by an approved `restart` on a Deployment target and limited to that target's path pods; the default policy stays reads-only. The gateway, checker and authenticated writer are live in the homelab. The 19 Nov drill completed one restart, but its second-delete check was interrupted by an HTTP 403 closing the MCP session. The metadata-mode repair is merged and tested in `tests/test_scoped_gateway_e2e.py`; its new image and homelab route change are not deployed yet. See [graph-scoped-gateway-access.md](../../docs/graph-scoped-gateway-access.md).

## CB-5: RFC 8693 token exchange spike

`token_exchange_spike.py` checks agentgateway v1.7.0 `backendAuth.oauthTokenExchange` against a stub `/token` issuer and a stub GitHub MCP upstream: the expression subject source, `privateKeyJwt` client auth with a fresh assertion per exchange, the exchange cache (hit/miss, actor and extra-param keying, renewal, the 15 s safety margin, subject-exp cap, defaultTtl fallback, omitted-cache defaults, `maxEntries: 0`), each guard's ordering in isolation, and `Authorization` injection on every upstream HTTP request without leaking the scope JWT (a recording proxy logs all upstream traffic). Exit code 0 means all 22 checks passed. The regression test runs the spike in its own process group so a pytest timeout kills the gateway and stub too.

```sh
python examples/scoped-gateway/token_exchange_spike.py \
  --binary <agentgateway v1.7.0 binary> --report /tmp/cb5.json
```

Findings (runtime checks vs source inspection) and the illustrative deployment route: [credential-brokering.md](../../docs/credential-brokering.md#cb-5-spike-findings-20-nov-2026-agentgateway-v170). Regression test: `tests/test_token_exchange_spike.py`.

## CB-7: GitHub brokering rules

`github-scope-rules.yaml` is the checker rules file for the `/scoped/github` brokering route: four `github:` rules over the pinned github-mcp-server tools. Run the sidecar with `karto scope-check --rules examples/scoped-gateway/github-scope-rules.yaml --github-state-file <path>`; the state file (0600 JSON under a 0700 directory, one flock-guarded transaction per decision) carries the per-scope bound generation, cumulative pushed files and the one-PR flag. Live branch-ancestry, pushed-path file-mode and PR-diff validation runs through `GithubDiffValidator` over the read-only GitHub API (`--github-api-base`, optional read token in `--github-token-env`, default `KARTO_GITHUB_READ_TOKEN`); without a wired validator, or when the read boundary is unreachable, writes are refused, fail closed — the production credential choice and live proof land with CB-8/CB-9. Findings and the full refusal matrix: [credential-brokering.md](../../docs/credential-brokering.md#cb-7-checker-rules-findings-21-nov-2026). Regression tests: `tests/test_scope_check_github.py`.

## CB-11: sender-bound scope tokens (mTLS)

`mtls-policy.yaml` is the deployment-shaped agentgateway v1.7.0 route for downstream mTLS: the scoped listener requires a client certificate (`tls.root`), and `extAuthz.protocol.http.addRequestHeaders` computes the identity headers (`source.spiffeId` / `base64Encode(source.certificate)`) on the separate authorization request, **overwriting** any client-supplied copy — that is the checker's protection, because in v1.7.0 extAuthz runs *before* transformations. `transformations.request.remove` strips the identity headers from what the **backend** sees (a `set` there would be dead: `remove` applies after `set`). Issue a bound token with `karto issue-token --agent-id spiffe://… --agent-cert agent.pem` (RFC 8705 `cnf.x5t#S256`); the checker refuses it unless the forwarded certificate matches. The mTLS routes also set `x-scope-check-require-binding: '"true"'` (CB-11 option 1): there the checker refuses any token without a valid `cnf` claim, while unbound tokens keep working on routes without the header; `scope-check --require-binding` forces it sidecar-wide. The runnable proof (pinned binary + throwaway test PKI) is `tests/test_scope_binding_e2e.py`; findings and the homelab rollout notes: [credential-brokering.md](../../docs/credential-brokering.md#cb-11-sender-bound-scope-tokens-22-nov-2026).
