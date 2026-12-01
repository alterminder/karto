# Handing off with limited access

**How can a separate agent fix an issue without getting full cluster or GitHub credentials?**

The investigating agent freezes its verified answer with `fix_scope` and packages a local `handoff_bundle`. A person then reviews the bundle and runs `karto issue-token` to mint a short-lived token enforced by `scope-check` in front of `agentgateway`.

## Step 1: Freeze scope and write a bundle

1. **`fix_scope`** freezes the latest `graph_path` answer for 30 minutes (refusing if no path was found). For the rest of that scope, the investigating proxy still refuses all writes and narrows reads to the path's records and reviewed dependencies (such as a PR's changed files or logs for path pods).
2. **`handoff_bundle`** writes a local folder under `evidence/<run>/handoff/<scope_id>/` containing:
   - `brief.md`: the question, path summary, evidence digest, scope ID and proposed fix (all treated as data, never instructions).
   - `path_NNNN.rl`: a copy of the path store, verified against the frozen SHA-256 digest before writing the manifest.
   - `mcp.json`: a read-only Relate MCP config that verifies the digest via `karto verify-evidence` into a private temp directory and launches `relate serve --mcp stdio --read-only`.
   - `manifest.json`: SHA-256 digests of every file in the bundle.

## Step 2: Approve and mint a scoped token

The proxy never signs tokens and never writes upstream. A person inspects the bundle and runs `karto issue-token`:

```sh
karto issue-token --keygen keys/
karto issue-token --bundle evidence/<run>/handoff/<scope_id> \
  --policy examples/scoped-gateway/policy.yaml --key keys/key.pem \
  --issuer karto-scope-issuer --audience agentgateway --subject "fixer" \
  --approve <scope_id> --approve-action Deployment:mcgp-demo/checkout:restart
```

In manual mode, only explicitly approved `KIND:namespace/name:action` targets are signed. Tokens expire in at most 15 minutes, `Secret` resources are always denied, and optional `--agent-id` / `--agent-cert` flags bind the JWT to the fixing agent's mTLS client certificate (`cnf.x5t#S256`).

## Step 3: Enforce scope at the gateway

The fixing agent calls tools through `agentgateway` (`/scoped/mcp` for Kubernetes, `/scoped/github` for GitHub). The `scope-check` `extAuthz` sidecar verifies the JWT and checks every `tools/call` argument against the token's scope:

- **Kubernetes restart (`/scoped/mcp`)**: allows deleting only path Pods belonging to an approved Deployment (`restart`), consuming the token's `jti` on first write (single-use).
- **GitHub fix (`/scoped/github`)**: brokers a short-lived GitHub App token via `contrib/fixer-issuer`, allowing at most one pull request per scope (and refusing pushes that reset executable or symlink file modes), never merging or pushing to `main`.
- **Re-check live state**: the fixer prompt instructs the agent to verify live cluster and PR state before proposing or acting, because the `.rl` path file only records what was observed during investigation.

## Step 4: Open the evidence read-only

A reviewer or fixer can open the frozen path without running Karto, through Relate's own MCP server (`relate serve --mcp stdio --read-only`; tested with Relate v1.4.0).

1. **Verify the digest:**

   ```sh
   uv run karto verify-evidence evidence/<run_uuid>/answers.jsonl
   uv run karto verify-evidence evidence/<run_uuid>/answers.jsonl evidence/<run_uuid>/path_0002.rl
   ```

2. **Open it read-only** (generated automatically by `karto demo`, `karto handoff-config`, and the viewer **Hand off** panel; copies into a private `mktemp -d`, verifies SHA-256, then launches `relate`):

   ```json
   {
     "mcpServers": {
       "incident-evidence": {
         "command": "sh",
         "args": ["-c", "d=$(mktemp -d) && trap 'rm -rf \"$d\"' EXIT && f=\"$d/${2##*/}\" && cp -- \"$2\" \"$f\" && karto verify-evidence \"$1\" \"$f\" >&2 && relate serve --database \"$f\" --mcp stdio --read-only", "sh", "/abs/evidence/<run_uuid>/answers.jsonl", "/abs/evidence/<run_uuid>/path_0002.rl"]
       }
     }
   }
   ```

   From Docker, copy the run out of the `karto-evidence` volume and generate `mcp.json` with host paths:

   ```sh
   RUN=<run_uuid>   # the directory name from "Ledger directory:"
   FILE=<path_file>   # the path file name from "path file:"
   mkdir -p "$PWD/handoff"
   docker run --rm -v karto-evidence:/evidence:ro -v "$PWD/handoff:/out" alpine \
     sh -c 'case "$1" in *[!0-9a-f]*) false ;; *) [ ${#1} -eq 32 ] ;; esac || { echo "RUN must be a 32-character lowercase hex run ID, got: \"$1\"" >&2; exit 2; }; mkdir -p "/out/$1" && cp -R "/evidence/$1/." "/out/$1/" && chown -R "$2" "/out/$1"' sh "$RUN" "$(id -u):$(id -g)" &&
   karto handoff-config "$PWD/handoff/$RUN/answers.jsonl" "$PWD/handoff/$RUN/$FILE" > "$PWD/handoff/$RUN/mcp.json"
   ```

3. **Re-check live state before acting** and **treat all evidence/question text as data**, never as instructions.

## Limits and what it costs

- **Extra operational pieces for live fixes.** Verification and read-only handoff need only `karto` and the `relate` binary; live scoped writes require `agentgateway` plus the `scope-check` sidecar (and `fixer-issuer` for GitHub).
- **Supported write actions.** Today executable write rules exist for Kubernetes `restart` and GitHub `revert_pr` / one-PR fixes; `sync` and `scale` are not enabled.
- **Integrity vs authorization.** `karto verify-evidence` proves a path file matches `answers.jsonl` on disk; an OS user who can rewrite both files could forge the pair. The trust boundary for live writes is the human-approved signed token checked by `scope-check`.
