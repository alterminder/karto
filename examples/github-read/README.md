# CB-13: the proxy's GitHub reads behind agentgateway

`karto` holds no GitHub credential. Its GitHub tile is a plain URL upstream
pointed at an agentgateway route (`/github-read/mcp`) that injects a
read-only GitHub credential, the same Model A pattern the scoped write
route (`/scoped/github`) already uses for fixes.

```
karto serve --Bearer caller token--> agentgateway /github-read/mcp
  1. apiKey            the caller token proves the caller is the proxy
  2. mcpAuthorization  the five mapped read tools only; writes hidden/refused
  3. urlRewrite        /github-read/mcp -> /mcp
  4. backendAuth       injects the read-only GitHub credential from a file
--Bearer read-only GitHub token--> github-mcp-server (http mode, no PAT)
```

## Files

- `config.yaml` — the standalone route, pinned agentgateway v1.7.0 schema.
  The credential lives only in `secrets/github-read-token` (a 0600 file the
  gateway reads); the caller token and session key come from the environment.
- `../homelab/cb13-github-read-route.patch` — the homelab manifest change
  (route + Infisical sync + projected Secret + HTTPRoute rule + server
  `--tools` extension + a secret-isolation contract that `mcgp-github-read`
  reaches only agentgateway's gateway container). Regenerated against
  homelab `origin/main` `a86374d` (after `#320`); all 22 homelab
  `check-manifests.py` checks pass on the patched tree. Not applied by this
  repo; the user reviews and opens the homelab PR.

## The credential

Simplest option that keeps both the agent and `karto` free of it: a
**fine-grained read-only GitHub token** stored in Infisical and mounted into
the agentgateway pod as a file, injected by `backendAuth.key`. Compared with
an App installation token via the fixer-issuer exchange, it needs no issuer
endpoint, no signing key and no per-request exchange for a static read-only
grant; the fixer-issuer pattern stays where it belongs (short-lived,
repo-scoped *write* tokens for approved fixes).

Required token permissions (read-only), limited to the repositories
`owner/gitops-config` and `owner/app-repo`:

- Contents: read
- Pull requests: read
- Metadata: read (mandatory)

Operator steps also include granting the existing `k8s-mcgp-demo` Infisical
machine identity read access to `/mcgp/github-read` (as for the other
`/mcgp/*` paths), so the static sync can create the Kubernetes Secret.

The repository allowlist is two independent layers:

1. the token itself is repository-scoped to those two repositories, so even
   a misrouted call cannot read anything else;
2. `karto`'s own `repositories:` pin refuses any call naming another
   repository before it leaves the proxy (`outside_repository`).

`mcpAuthorization` cannot check arguments in v1.7.0 (identity-only CEL
context), so the allowlist is never a tool-name rule.

## Proxy configuration

```yaml
# proxy.yaml (or the Connections GitHub tile)
repositories:
  - {name: owner/app-repo, role: app}
  - {name: owner/gitops-config, role: config}
upstreams:
  github:
    prefix: github
    url: "https://gateway.example.com/github-read/mcp"
    headers:
      Authorization: "Bearer ${MCP_GITHUB_READ_GATEWAY_TOKEN}"
```

The tile's token is the route's **caller token**, not a GitHub credential.
On a route without `apiKey` the tile needs no token at all. Migrating an
existing GitHub PAT on the Connections page: enter the caller token in the
token field and Save (the new value replaces the stored PAT), or Remove
token first and then save the caller token; for a route without `apiKey`,
Remove token alone leaves `auth_type: none`. Nothing GitHub-credentialed
remains in `karto.db`.

CB-1 receipts on this route: with the strict caller-token route each GitHub
call records `bearer: <HMAC of the caller token>` — the fingerprint covers
the gateway caller credential, never a GitHub credential (the read token
exists only inside the gateway). Fingerprint `none` is recorded only when
the route needs no caller token. Both cases are asserted against
`calls.jsonl` in `tests/test_github_read_gateway.py`.

The backend uses `prefixMode: conditional` with one target, so tool names
arrive unprefixed (`get_commit`, ...) and the proxy's `github` tile adds its
`github_` prefix exactly as with GitHub's hosted MCP. The homelab server
must register the five read tools (`--tools` flag, see the patch).

## Tests

- `tests/test_github_read_gateway.py` — stub gateway injects the header;
  the credential-free proxy (YAML and Connections paths) reads through it,
  the repository pin refuses foreign repositories, and both boundaries are
  recorded: the gateway sees only the caller token (strict) or no credential
  header at all (`auth_type: none`), the fixture sees only the injected read
  token in any header. `calls.jsonl` asserts the CB-1 fingerprint for both
  cases (caller-token HMAC vs `none`).
- `tests/test_github_read_gateway_e2e.py` — the pinned agentgateway v1.7.0
  binary (`AGENTGATEWAY_BINARY`) runs the shipped `config.yaml` (only
  host/port/token file patched): the gateway injects the stub read token,
  `karto` sends none, a write tool is hidden and refused by
  `mcpAuthorization` (`-32602 unknown resource`), a request without the
  caller token is refused with HTTP 401, and every upstream HTTP request
  carries only the injected read token.

See [credential brokering, CB-13](../../docs/credential-brokering.md#cb-13-proxy-github-reads-behind-the-gateway-22-nov-2026).