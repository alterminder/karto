# Fixer issuer

This service lets a fixing agent open a GitHub pull request without ever holding a GitHub credential. The agent holds only a scope token from `karto issue-token`. agentgateway exchanges that token here for a short-lived GitHub App token that covers one repository, and adds it to the upstream request. See [Hand off a fix with limited access](../../docs/site/handoff.md) for the whole flow.

The issuer only issues tokens. It doesn't change any cluster or GitHub setting.

## What `POST /token` does

1. Checks that the caller is the gateway. The gateway signs a client assertion with its key (RFC 7523 `private_key_jwt`). The verified client ID becomes the recorded actor.
2. Checks the scope token: an ES256 signature against the scope issuer's JWKS, `iss=karto-scope-issuer`, `aud=agentgateway`, no clock leeway, and an approved `revert_pr` action with a repository. The repository always comes from the signed scope, never from tool arguments.
3. Creates a GitHub App installation token for that one repository, with `contents: write` and `pull_requests: write` only.
4. Returns an RFC 8693 response whose `expires_in` ends no later than the scope token.
5. Appends one line to `issuance.jsonl`, mode `0600`: the scope ID, `jti`, subject, actor, repository, permissions, a 12-character SHA-256 fingerprint and the times. It never writes the token.
6. Revokes the installation token when it expires.

## Run it

```sh
python contrib/fixer-issuer/server.py \
  --jwks keys/jwks.json \
  --gateway-key keys/gateway-public.pem \
  --client-id agentgateway-fixer \
  --assertion-audience https://fixer-issuer.example.com:8443/token \
  --app-id <github-app-id> --app-key secrets/github-app.pem \
  --issuance var/issuance.jsonl --host 127.0.0.1 --port 8443
```

Allow only the agentgateway pod to reach the issuer, for example with a NetworkPolicy. On the gateway side, configure the route with `backendAuth.oauthTokenExchange`, `subjectToken.source.expression: 'jwt.rawToken.unredacted()'` and `clientAuth.method: privateKeyJwt`. [Credential brokering](../../docs/design/credential-brokering.md) has an example route.

## Tests

- `tests/test_fixer_issuer.py` tests the exchange with a stub GitHub client. It covers issuance, the fingerprint-only log, revocation at expiry, and refusals for a wrong audience, an expired token, a wrong client assertion and a repository outside the scope.
- `tests/test_fixer_issuer_e2e.py` runs agentgateway v1.7.0 against this issuer and checks that the stub upstream sees only the issued token. Set `AGENTGATEWAY_BINARY` to run it.

No test calls the real GitHub API. `GitHubAppClient` is the production client, and the tests replace it with a stub.
