# Scoped gateway examples

These files configure and test the scoped routes that a fixing agent uses after a handoff. See [Hand off a fix with limited access](../../docs/site/handoff.md) for the whole flow, and [Graph-scoped gateway access](../../docs/design/graph-scoped-gateway-access.md) for the design.

| File | What it is |
| --- | --- |
| `policy.yaml` | An example approval policy for `karto issue-token`. By default it allows reads only. |
| `scope-rules.yaml` | The default tool rules for `karto scope-check` on `/scoped/mcp`. |
| `github-scope-rules.yaml` | Tool rules for `karto scope-check` on `/scoped/github`. |
| `mtls-policy.yaml` | An agentgateway v1.7.0 route that requires a client certificate and passes the agent's identity to `scope-check`. |
| `spike.py` | A self-contained check of the scoped read route. |
| `token_exchange_spike.py` | A self-contained check of agentgateway's token exchange. |

## Check the scoped read route

```sh
python examples/scoped-gateway/spike.py \
  --binary /path/to/agentgateway \
  --path-file evidence/<run>/path_0001.rl
```

The script starts a stub MCP server, a local agentgateway with `jwtAuth` and an `extAuthz` scope checker. It signs a token that lists the pods of the saved answer path, and then tries several calls:

- A pod on the path is allowed.
- A pod outside the path, a missing token, an expired token, a token without the `incident` claim and a JSON-RPC batch are refused.

Exit code 0 means every case behaved as expected. The script writes local temporary files only. Its test token lasts 30 minutes. `karto issue-token` caps real tokens at 15 minutes.

## Check the token exchange for GitHub fixes

```sh
python examples/scoped-gateway/token_exchange_spike.py \
  --binary /path/to/agentgateway --report token-exchange-report.json
```

The script runs agentgateway's `backendAuth.oauthTokenExchange` against a stub `/token` issuer and a stub GitHub MCP server. It runs 22 checks, among them:

- the `privateKeyJwt` client assertion, created fresh for each exchange
- the exchange cache: hits, misses, renewal and the 15-second safety margin
- the order of each guard
- the `Authorization` header on every upstream request, without the scope token leaking

Exit code 0 means all 22 checks passed. `tests/test_token_exchange_spike.py` runs it as a regression test.

## Enforce GitHub fixes

Run the sidecar with the GitHub rules:

```sh
karto scope-check --rules examples/scoped-gateway/github-scope-rules.yaml --github-state-file <path>
```

The state file records, for each scope, the pushed files and whether the one allowed pull request exists. It has mode `0600`. `scope-check` checks branch ancestry, file modes and the pull request diff against the read-only GitHub API. Set the read token in `--github-token-env`, which defaults to `KARTO_GITHUB_READ_TOKEN`. If the API is unreachable, `scope-check` refuses the write. `tests/test_scope_check_github.py` covers the rules.

## Bind tokens to the agent's certificate

With `mtls-policy.yaml`, the scoped listener requires a client certificate. The gateway passes the agent's SPIFFE ID and certificate to `scope-check` in request headers, and overwrites any copy that the client sent.

1. Sign a bound token:

   ```sh
   karto issue-token ... --agent-id spiffe://example.org/fixer --agent-cert agent.pem
   ```

2. `scope-check` refuses that token unless the forwarded certificate matches it.

On routes that set `x-scope-check-require-binding`, `scope-check` refuses every token without a certificate binding. To require binding on every route, start `scope-check` with `--require-binding`. `tests/test_scope_binding_e2e.py` proves the setup with a pinned agentgateway and a throwaway test PKI.
