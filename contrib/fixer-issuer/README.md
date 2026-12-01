# Fixer issuer: GitHub behind agentgateway

The credential broker of [credential brokering](../../docs/design/credential-brokering.md).
The fixing agent holds only a scope JWT; agentgateway exchanges that JWT here
(RFC 8693) for a repository-scoped GitHub App installation token and injects
only the token it gets back upstream. The agent never holds a GitHub credential.
**This is the issuer only** — no cluster or GitHub settings are changed here.

`POST /token`:

1. Authenticates the gateway with `private_key_jwt` (RFC 7523): a client
   assertion signed by the gateway's key, `iss` = `sub` = the client id,
   `aud` = this endpoint's URL. The verified client id is the recorded actor.
2. Verifies `subject_token`: the scope JWT, ES256 against the scope issuer's
   JWKS, `iss=karto-scope-issuer`, `aud=agentgateway`, leeway 0, `exp` respected,
   with an approved `revert_pr` action carrying a nonempty `repo` from the
   signed scope (never tool arguments or OAuth `resource` parameters).
3. Mints an installation token restricted to that one repository and
   `{contents: write, pull_requests: write}` through an injectable GitHub client.
4. Answers RFC 8693 with `expires_in` no later than the scope token's `exp`.
5. Appends one line per issuance to `issuance.jsonl` (0600): scope id, jti,
   subject, actor, repository, permissions, SHA-256 fingerprint (`[:12]`),
   iat/exp. **Never the token.**
6. Revokes the installation token (`DELETE /installation/token`) at expiry.

The GitHub boundary is the `GitHubClient` protocol; `GitHubAppClient` is the
production implementation (App JWT → installation lookup → scoped access
token). Tests inject a stub and make no real GitHub calls.

## Run

```sh
python contrib/fixer-issuer/server.py \
  --jwks keys/jwks.json \
  --gateway-key keys/gateway-public.pem \
  --client-id agentgateway-fixer \
  --assertion-audience https://fixer-issuer.karto.svc:8443/token \
  --app-id <github-app-id> --app-key secrets/github-app.pem \
  --issuance var/issuance.jsonl --host 127.0.0.1 --port 8443
```

Reachable only from the agentgateway pod (NetworkPolicy). The gateway route
(`backendAuth.oauthTokenExchange`, `subjectToken.source.expression:
'jwt.rawToken.unredacted()'`, `clientAuth.method: privateKeyJwt`) is the
illustrative deployment config in the design note; the token exchange spike verified the policy
chain and exchange fields against local stubs.

## Tests

- `tests/test_fixer_issuer.py` — the exchange logic with a stub GitHub client:
  issuance and its fingerprint-only ledger, revocation at expiry, and refusal
  on bad audience, expired token, wrong client assertion and a repository
  outside the scope.
- `tests/test_fixer_issuer_e2e.py` — the pinned agentgateway v1.7.0 exchanges a
  scope JWT at this issuer and the stub upstream sees only the minted token
  (set `AGENTGATEWAY_BINARY`).