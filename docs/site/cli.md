# CLI reference

**Which commands does the `karto` CLI have, and which options do they take?**

Each section below is the `--help` output of one command. This page is generated from the CLI source. To update it, run `uv run python scripts/gen_cli_reference.py`.

| Command | What it does |
| --- | --- |
| [`karto spike`](#karto-spike) | check that Relate and FastMCP work here, with latency numbers |
| [`karto demo`](#karto-demo) | replay three scripted questions through the proxy and open the viewer |
| [`karto export-static`](#karto-export-static) | run the replay headless and write a self-contained static viewer site |
| [`karto check-mappings`](#karto-check-mappings) | lint mapping YAML for missing producers, join keys and duplicate identities |
| [`karto audit`](#karto-audit) | run named read-only queries over past runs' ledger metadata |
| [`karto views`](#karto-views) | list named graph views (saved read-only Cypher) or run one over a recorded run |
| [`karto verify-evidence`](#karto-verify-evidence) | check each path file against the SHA-256 in its answer_path record |
| [`karto handoff-config`](#karto-handoff-config) | print the fixer's gated MCP config with absolute paths, only if verify-evidence passes (run it on the host after a Docker export) |
| [`karto issue-token`](#karto-issue-token) | sign a short-lived graph-scope JWT from a verified handoff bundle |
| [`karto scope-check`](#karto-scope-check) | run the agentgateway extAuthz sidecar that enforces the token's scope |
| [`karto config`](#karto-config) | manage Connections store configuration and stored secrets |
| [`karto serve`](#karto-serve) | serve the read-only proxy, one agent per process and port |

## karto spike

```text
usage: karto spike [-h]

Check that the embedded Relate graph and the FastMCP proxy work on this machine.
Prints a sample path and latency numbers. This does not run an agent.

options:
  -h, --help  show this help message and exit
```

## karto demo

```text
usage: karto demo [-h] [--scenario {synthetic,homelab}] [--config CONFIG]
                  [--evidence-root EVIDENCE_ROOT] [--viewer-host VIEWER_HOST]
                  [--viewer-port VIEWER_PORT] [--no-viewer] [--step-delay STEP_DELAY]
                  [--exit] [--fixer]

Replay three scripted questions through the real proxy. By default the upstreams are
synthetic fixtures. --scenario homelab replays redacted captures from a real cluster
instead. No cluster or model key is needed. The viewer listens on 127.0.0.1:8765. The
ledger and handoff paths print after question 3, and the demo then waits for Ctrl+C.
--exit skips that wait. --no-viewer runs headless.

options:
  -h, --help            show this help message and exit
  --scenario {synthetic,homelab}
                        replay synthetic fixtures (default) or redacted captures from
                        a real cluster
  --config CONFIG       proxy config file (lookup: explicit --config, cwd proxy.yaml,
                        source-checkout proxy.yaml, then bundled replay config)
  --evidence-root EVIDENCE_ROOT
                        ledger root (default: from config)
  --viewer-host VIEWER_HOST
                        session viewer bind host (default: 127.0.0.1, or 0.0.0.0 in
                        Docker)
  --viewer-port VIEWER_PORT
                        session viewer bind port (default: 8765; if busy, the next
                        free port up to 8775, then any free port; an explicitly given
                        busy port runs without the viewer)
  --no-viewer           do not serve the session viewer
  --step-delay STEP_DELAY
                        seconds to pause between demo steps while the viewer is on
  --exit                quit as soon as the demo finishes instead of serving until
                        Ctrl+C
  --fixer               after the investigation, run the local scoped fixer loop
                        through agentgateway v1.7.0 + scope-check against a stub
                        writer (no cluster is touched)
```

## karto export-static

```text
usage: karto export-static [-h] --out OUT [--scenario {synthetic,homelab}]
                           [--config CONFIG] [--scenarios-dir SCENARIOS_DIR]

Run the scripted replay headless and write a self-contained, read-only static site:
the viewer page plus JSON snapshots of every step, answers, incidents list, path
subgraphs and join statistics. Uses relative paths only, with no external network
calls.

options:
  -h, --help            show this help message and exit
  --out OUT             output directory for the static replay site
  --scenario {synthetic,homelab}
                        replay synthetic fixtures (default) or redacted captures from
                        a real cluster
  --config CONFIG       proxy config file (lookup: explicit --config, cwd proxy.yaml,
                        source-checkout proxy.yaml, then bundled replay config)
  --scenarios-dir SCENARIOS_DIR
                        directory of recorded incident scenarios to include in the
                        replay player (default: replay/scenarios if present, otherwise
                        none; pass empty string to omit)
```

## karto check-mappings

```text
usage: karto check-mappings [-h] [--config CONFIG] [paths ...]

Statically check mapping files or directories without starting the proxy. Explicit
paths form one mapping set. By default, check the shipped mappings and the active
config's mappings independently. Print one file:line diagnostic per error; exit 1 on
errors, 0 when clean.

positional arguments:
  paths            mapping YAML files or directories

options:
  -h, --help       show this help message and exit
  --config CONFIG  active proxy config for the default mapping lookup
```

## karto audit

```text
usage: karto audit [-h] [--evidence-dir EVIDENCE_DIR] [--json]
                   {list,recurring-gaps,empty-upstreams,partial-paths,unused-rules,refusals,credentials}

Aggregate recorded ledger metadata across all runs without writing files or contacting
upstreams. Path exports are not opened or verified. Empty-result counts cover mapped
tools; older runs say not recorded. Unreadable or oversized ledger files are skipped
with notes.

positional arguments:
  {list,recurring-gaps,empty-upstreams,partial-paths,unused-rules,refusals,credentials}
                        query name, or list available queries

options:
  -h, --help            show this help message and exit
  --evidence-dir EVIDENCE_DIR
                        ledger root (default: ./evidence)
  --json                print JSON instead of a plain table
```

## karto views

```text
usage: karto views [-h] [--evidence-dir EVIDENCE_DIR] [--run RUN_ID] [--json]
                   [{cross-server-links,what-each-call-saw,unlinked-records,change-chain}]

Named graph views ('lenses'): each is one read-only Cypher statement over the session
graph, and the Cypher text is shown with the results. Without a name, list every view
with its description and Cypher. With a name, run it over a recorded run's digest-
verified path exports (the recorded graph), newest run first unless --run names one.
No upstream is contacted and nothing is written.

positional arguments:
  {cross-server-links,what-each-call-saw,unlinked-records,change-chain}
                        view name, or omit to list all views

options:
  -h, --help            show this help message and exit
  --evidence-dir EVIDENCE_DIR
                        ledger root (default: ./evidence)
  --run, --session RUN_ID
                        recorded run ID (default: the newest run)
  --json                print JSON instead of plain text
```

## karto verify-evidence

```text
usage: karto verify-evidence [-h] answers [path_file]

Verify path-file SHA-256 against a trusted answers.jsonl ledger. Missing files or
mismatches exit nonzero. This is integrity relative to that ledger, not an
authorization boundary: it neither serves Relate nor authorizes a fix.

positional arguments:
  answers     the session's answers.jsonl
  path_file   one path file to check (default: every path file the answers name)

options:
  -h, --help  show this help message and exit
```

## karto handoff-config

```text
usage: karto handoff-config [-h] answers path_file

Verify evidence first, then print gated MCP JSON with absolute host paths. Missing
files or mismatches exit nonzero with no config. Run on the host after Docker export;
the reader's host needs the separate signed relate binary. The gate copies, verifies
and serves that same private copy read-only. It assumes a trusted ledger and does not
authorize writes.

positional arguments:
  answers     the exported answers.jsonl
  path_file   the exported path file

options:
  -h, --help  show this help message and exit
```

## karto issue-token

```text
usage: karto issue-token [-h] [--keygen DIR] [--bundle BUNDLE] [--policy POLICY]
                         [--key KEY] [--issuer ISSUER] [--audience AUDIENCE]
                         [--subject SUBJECT] [--approve APPROVE]
                         [--approve-action KIND:RESOURCE:ACTION]
                         [--audit-dir AUDIT_DIR] [--agent-id SPIFFE_ID]
                         [--agent-cert PEM]

Verify a handoff bundle (manifest digests, O_NOFOLLOW reads), apply the approval
policy and sign a short-lived ES256 JWT listing the approved scope. manual mode signs
only when --approve equals the bundle's scope_id and --approve-action selects at least
one grantable action (read the bundle first); auto mode signs only when every policy
condition passes. The token goes to stdout only; an audit record (never the token) is
written to the audit directory. Read-only towards every upstream. --keygen DIR instead
creates an ES256 key pair (private key 0600) and a JWKS file for agentgateway and
scope-check.

options:
  -h, --help            show this help message and exit
  --keygen DIR          create key.pem and jwks.json in DIR instead of issuing
  --bundle BUNDLE       the handoff bundle directory
  --policy POLICY       approval policy YAML (see examples/scoped-gateway/policy.yaml)
  --key KEY             private key PEM (from --keygen)
  --issuer ISSUER       the iss claim
  --audience AUDIENCE   the aud claim
  --subject SUBJECT     the sub claim: who asked (free text)
  --approve APPROVE     manual mode: the bundle's scope_id, typed after reading the
                        bundle
  --approve-action KIND:RESOURCE:ACTION
                        manual mode: approve this exact action; RESOURCE is
                        namespace/name or name; repeatable
  --audit-dir AUDIT_DIR
                        audit record directory (default: issued/ next to the bundle,
                        never inside it)
  --agent-id SPIFFE_ID  bind the token to this agent identity (spiffe://...); signs
                        the RFC 8705 cnf.x5t#S256 thumbprint of --agent-cert, so the
                        token is useless without the agent's mTLS key. Omit both for
                        an unbound bearer token
  --agent-cert PEM      the agent's client certificate (exactly one PEM block); its
                        first SPIFFE URI SAN must equal --agent-id; requires --agent-
                        id
```

## karto scope-check

```text
usage: karto scope-check [-h] --jwks JWKS --issuer ISSUER --audience AUDIENCE
                         --rules RULES [--host HOST] [--port PORT]
                         [--state-file STATE_FILE]
                         [--github-state-file GITHUB_STATE_FILE]
                         [--github-api-base GITHUB_API_BASE]
                         [--github-token-env GITHUB_TOKEN_ENV] [--require-binding]
                         [--log-level {DEBUG,INFO,WARNING,ERROR}]

The agentgateway extAuthz HTTP service, run as a sidecar on localhost. Re-verifies the
token forwarded in x-scope-token (leeway 0, all scope claims required) and allows a
tools/call only when its arguments name a resource in the token's scope, per the rules
file. A write rule (action + target_kind) also requires the approved action and pod in
the token, and each allowed write consumes the token's jti (single use; reads stay
allowed until exp). The protocol verbs pass with a valid token and no body: GET (SSE
stream) and DELETE (session end); any other HTTP method is refused. Fails closed: no
batches, no missing or truncated body on POST, unknown methods and tools refused. One
log line per decision (tool calls and denies at INFO, other allows at DEBUG); the
token is never logged. It calls no upstream; the only files it writes are the optional
--state-file and --github-state-file. A github: rule enforces the signed scope over
the brokering route's four GitHub tools: approved repository only, branch
fix/<scope_id> only rooted at the signed base_branch (never the live default unless
verified equal), push paths exactly equal to an approved_paths file, a cumulative
20-file push cap and one PR per scope in durable state guarded by a process-shared
file lock. Branch ancestry and the actual PR diff are verified through the read-only
GitHub API (--github-api-base; token in --github-token-env, public repos read
anonymously); if that boundary cannot be reached, the write is refused (fail closed).
PRs are not single-use on the jti. A token signed with issue-token --agent-id/--agent-
cert is certificate-bound: the gateway must forward the verified downstream identity
in x-agent-spiffe-id and x-agent-client-cert (base64 PEM, from source.tls, client
copies overwritten); a missing or mismatched identity denies every request. Unbound
tokens behave as before, unless the route sends x-scope-check-require-binding: true
(gateway-set via extAuthz addRequestHeaders) or --require-binding is set: then a token
without a valid cnf claim is denied too. The header can only make checks stricter.

options:
  -h, --help            show this help message and exit
  --jwks JWKS           JWKS file (from issue-token --keygen)
  --issuer ISSUER       the required iss claim
  --audience AUDIENCE   the required aud claim
  --rules RULES         tool rules YAML (see examples/scoped-gateway/scope-rules.yaml)
  --host HOST           bind host (default: 127.0.0.1)
  --port PORT           bind port (default: 8080)
  --state-file STATE_FILE
                        append-only 0600 file of consumed write jtis, so a sidecar
                        restart keeps single use (one instance assumed)
  --github-state-file GITHUB_STATE_FILE
                        0600 JSON file (under a 0700 directory) of per-scope GitHub
                        write state: bound generation, cumulative pushed files, one-PR
                        flag (rules with github:)
  --github-api-base GITHUB_API_BASE
                        GitHub REST base for the read-only diff/ancestry checks of
                        github: rules
  --github-token-env GITHUB_TOKEN_ENV
                        environment variable holding the read-only GitHub token
                        (optional; public repositories read anonymously)
  --require-binding     always require a certificate-bound token (cnf claim);
                        otherwise only routes that send x-scope-check-require-binding:
                        true require it
  --log-level {DEBUG,INFO,WARNING,ERROR}
                        decision log level (default: INFO; DEBUG also logs non-tool-
                        call allows)
```

## karto config

```text
usage: karto config [-h] {encrypt-secrets} ...

Manage the Connections settings store (karto.db).

positional arguments:
  {encrypt-secrets}
    encrypt-secrets  re-encrypt every stored secret in karto.db with KARTO_DB_KEY or
                     KARTO_DB_KEY_FILE

options:
  -h, --help         show this help message and exit
```

### karto config encrypt-secrets

```text
usage: karto config encrypt-secrets [-h] [--data-dir DATA_DIR]

One-shot migration: decrypt every stored secret in karto.db (legacy plaintext rows and
already-encrypted rows), encrypt them with AES-256-GCM using KARTO_DB_KEY or
KARTO_DB_KEY_FILE, rewrite them inside one write transaction, and VACUUM the database.
The write lock covers the whole migration, so a token saved by a running proxy during
it is kept, not restored to an older one. Fails closed without modifying the database
when the key is missing or wrong.

options:
  -h, --help           show this help message and exit
  --data-dir DATA_DIR  Connections store directory holding karto.db (default:
                       $KARTO_DATA_DIR, else $XDG_DATA_HOME/karto/data, else
                       ~/.local/share/karto/data)
```

## karto serve

```text
usage: karto serve [-h] [--config CONFIG] [--stdio | --http] [--host HOST]
                   [--port PORT] [--viewer-host VIEWER_HOST]
                   [--viewer-port VIEWER_PORT] [--no-viewer] [--data-dir DATA_DIR]

One proxy process serves one agent session. Over HTTP the proxy does not refuse a
second client: modern MCP clients send no stable session ID, so there is nothing
reliable to refuse against. Every client that connects shares the same process-level
graph, mapper and ledger, so a second client reads and extends the first client's
evidence. One agent per process is a deployment rule, not an enforced lock: separate
agents require separate proxy processes and ports. Independent MCP sessions are not
isolation. Stdio normally means one chat, process and graph. new_session or POST
/api/session/new resets per unrelated incident; follow-up questions reuse the graph.
All upstream writes are refused: mapped-server read hints or reviewed read_tools allow
reads, write_tools overrides come first, and Other MCP fails closed. fix_scope is
shipped: with one configured repository it restricts reads for a chat proposal that
says nothing was written, never permits writes. proxy.yaml seeds Connections only
once; then owner-only SQLite wins for upstreams. Viewer writes check Host and Origin
and require an admin token when --viewer-host is off loopback.

options:
  -h, --help            show this help message and exit
  --config CONFIG       proxy config file (lookup: explicit --config, cwd proxy.yaml,
                        source-checkout proxy.yaml, then bundled replay config)
  --stdio               serve over stdio (the default)
  --http                serve over streamable HTTP (one trusted agent; all clients
                        share the session graph and ledger)
  --host HOST           HTTP bind host (default: 127.0.0.1)
  --port PORT           HTTP bind port (default: 8000)
  --viewer-host VIEWER_HOST
                        session viewer bind host (default: 127.0.0.1; use 0.0.0.0 in
                        Docker)
  --viewer-port VIEWER_PORT
                        session viewer bind port (default: 8765; if busy, the next
                        free port up to 8775, then any free port; an explicitly given
                        busy port runs without the viewer)
  --no-viewer           do not serve the session viewer
  --data-dir DATA_DIR   Connections store directory holding karto.db (default:
                        $KARTO_DATA_DIR, else $XDG_DATA_HOME/karto/data, else
                        ~/.local/share/karto/data; directory 0700, file 0600)
```
