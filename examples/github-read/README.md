# GitHub reads behind agentgateway

This example keeps GitHub credentials out of both the agent and Karto. Karto's `github` upstream points at an agentgateway route, `/github-read/mcp`, and the gateway adds a read-only GitHub token to each request. The scoped write route `/scoped/github` uses the same pattern for fixes.

```text
karto serve
  | Bearer <caller token>
  v
agentgateway /github-read/mcp
  1. apiKey            checks that the caller is Karto
  2. mcpAuthorization  allows the five mapped read tools only
  3. urlRewrite        /github-read/mcp becomes /mcp
  4. backendAuth       adds the read-only GitHub token from a file
  | Bearer <read-only GitHub token>
  v
github-mcp-server, in HTTP mode, with no token of its own
```

`config.yaml` is the route, for the agentgateway v1.7.0 schema. The gateway reads the GitHub token from `secrets/github-read-token`, a file with mode `0600`. The caller token and the session key come from the environment.

## Create the GitHub token

Use a fine-grained GitHub token, limited to your repositories, with these read-only permissions:

- Contents: read
- Pull requests: read
- Metadata: read

Store it in your secret manager and mount it into the agentgateway pod as a file. A static read token is simpler than an App token from `contrib/fixer-issuer`: it needs no issuer, no signing key and no exchange per request. Keep the fixer issuer for short-lived write tokens.

Two separate layers limit the repositories:

1. The token covers only your repositories, so a misrouted call can't read anything else.
2. Karto's `repositories` setting refuses a call that names any other repository before the call leaves Karto.

`mcpAuthorization` can't check tool arguments in v1.7.0, so the repository limit can't be a tool-name rule.

## Configure Karto

```yaml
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

The token in this upstream is the route's caller token, not a GitHub credential. If the route has no `apiKey` check, the upstream needs no token at all.

To replace a GitHub token that you stored earlier on the Connections page, enter the caller token and click **Save**. The new value replaces the old one, so no GitHub credential stays in `karto.db`.

The route uses `prefixMode: conditional` with one target, so tool names arrive without a prefix, such as `get_commit`. Karto adds the `github_` prefix, the same as with GitHub's hosted MCP server. Start `github-mcp-server` with `--tools` set to the five read tools.

## What Karto records

Each GitHub call in `calls.jsonl` records an HMAC fingerprint of the caller token. Karto never sees the GitHub token, so it can't record it. When the route needs no caller token, the fingerprint is `none`.

## Tests

- `tests/test_github_read_gateway.py` uses a stub gateway. It checks that Karto reads without a GitHub credential, refuses other repositories, and records the right fingerprint.
- `tests/test_github_read_gateway_e2e.py` runs the shipped `config.yaml` on agentgateway v1.7.0. It checks that the gateway adds the read token, that Karto sends none, that a write tool is hidden and refused, and that a request without the caller token gets HTTP 401. Set `AGENTGATEWAY_BINARY` to run it.

[Credential brokering](../../docs/design/credential-brokering.md) explains the design.
