# Karto

**Karto** ([karto.im](https://karto.im)) is an **MCP context graph proxy** — point it at your MCP servers, and a graph of what the agent has seen builds itself while the agent works.

Every tool call is mapped: links join only records that share an exact normalised ID, and each link cites the call that produced it. Karto sits between your AI agent and its MCP servers, forwards read calls, refuses write calls, writes a redacted copy of mapped results into a session-scoped [Relate](https://github.com/relatedb/relate) graph, and gives the agent read-only graph tools (`graph_path`, `graph_neighbours`, `graph_query`, `evidence_query`) so cross-server questions return a single cited path instead of raw JSON blobs.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screens/replay-hero-01-1440-dark.png">
  <img alt="Karto replay viewer showing linked Alert, Pod, ImageTag, Commit, and PullRequest path with call citations" src="docs/screens/replay-hero-01-1440-light.png">
</picture>

- **Plain-language overview:** [How it works](docs/how-it-works.md) ([diagram](docs/site/how-it-works.svg))
- **Client, gateway & runtime integrations:** [Integrations](docs/site/integrations.md) ([two-agent handoff diagram](docs/site/kagent-fix-architecture.svg))
- **Live cluster & operator guide:** [Live setup](docs/live-setup.md) (local Kubernetes `k8s` profile, `agentgateway`, RBAC, Connections UI, credential scrubbing, SQLite encryption)
- **Evaluations & roadmap:** [Evaluation](docs/evaluation.md) · [Round 3 overview](docs/eval-round3-overview.md) · [Concept & roadmap](docs/concept-and-roadmap.md)

---

## Run it (judge route)

Not sure which route fits your setup? Open [`docs/try-it.html`](docs/try-it.html) (works directly from `file://` or GitHub Pages) to pick what you want to run and get the shortest command set.

About two minutes, no cluster and no API key: `karto demo` replays synthetic fixtures shaped like real GitHub, Kubernetes, and Grafana MCP servers (`fixtures/README.md`).

```sh
uv sync && uv run karto demo
# Or without cloning:
uvx --from git+https://github.com/alterminder/karto karto demo
# Or in Docker (non-root, keeps ledger in named volume):
docker build -t karto:dev . && docker run --rm -p 8765:8765 -v karto-evidence:/app/evidence karto:dev
```

Open the printed viewer URL (normally <http://127.0.0.1:8765>). Add `--exit` to quit after the replay finishes, or `--no-viewer` for headless mode.

What the replay walks through:
1. `github_pull_request_read(42)` + `github_list_commits` + `kubernetes_pods_list` + `grafana_alerting_rules_read` build a connected chain:
   `Alert CheckoutHigh5xx/shop/checkout-7f9c -> Pod shop/checkout-7f9c -> ImageTag 1c1c15b… -> Commit 1c1c15b… -> PullRequest 42` with source timestamps and tool-call citations (**linked, not caused**).
2. `kubernetes_events_list` links `Event shop/payments-9a1b/BackOff -> Pod shop/payments-9a1b -> ImageTag 40c4770…` with observed `OOMKilled` termination metadata.
3. The viewer defaults to **Answer only** (horizontal path lane with per-kind tints and source times) and lets you toggle the full type-column graph, **ToolCalls** provenance nodes, saved **View** lenses, and **Incidents** history (`path_0001.rl`–`path_0005.rl` verified via SHA-256 against `answers.jsonl`). See also [`samples/incident_path.rl`](samples/README.md) (`uv run pytest tests/test_samples.py`).

### Full investigate → fix loop on one laptop (`--fixer`)

To run the full investigation, `fix_scope`, local `handoff_bundle`, ES256 `issue-token`, and `agentgateway` + `scope-check` enforcement (including JSON-RPC `-32001` refusals and single-use replay protection) against a loopback stub writer with no cluster:

```sh
uv run karto demo --fixer
# Or without cloning:
uvx --from git+https://github.com/alterminder/karto karto demo --fixer
# Or in Docker (no runtime download; runs non-root):
docker build -t karto:dev . && docker run --rm -p 127.0.0.1:8765:8765 karto:dev demo --fixer
```

On `uv`/`uvx`, `--fixer` downloads and SHA-256-verifies `agentgateway` v1.7.0 (Darwin arm64, Linux amd64/arm64) into `~/.cache/mcgp/agentgateway/v1.7.0/`; set `AGENTGATEWAY_BINARY=/path/to/agentgateway` to use a pre-installed binary.

### Investigate your own local cluster

Docker Desktop (`kind`, `k3d`, Docker Desktop Kubernetes, or flattened `minikube`) and native Linux setups are documented in [`docs/live-setup.md`](docs/live-setup.md#local-cluster-investigation-k8s-profile).

### Open the static replay

Export a self-contained static HTML/JS bundle (works offline from `file://` or GitHub Pages via [`.github/workflows/static-replay.yml`](.github/workflows/static-replay.yml)):

```sh
uv run karto export-static --out dist/static-replay
python3 -m http.server -d dist/static-replay 8766
```

![Karto static replay landing and graph viewer](docs/screens/replay-hero-01-1440-light.png)

When the optional `relate-viz` extra (`neo4j-viz==1.14.0`, GPL-3.0-only) is installed (`uv sync --extra relate-viz`), `karto export-static` also emits standalone Relate graph viewer pages (`scenarios/<id>/relate-viewer.html`); otherwise they are omitted and the exported site stays Apache-2.0.

---

## Is it useful?

- **Round 1 (60 Sonnet 5.5 runs):** proxy **30/30** correct endpoints and **0** unsupported links vs direct **29/30** and **1**; median tokens **87,993.5 vs 32,021.5**, median time **16.6s vs 11.2s**.
- **Round 2 (130 runs, larger 300-pod seeded world):** Sonnet 5.5 scored **30/30 proxy vs 23/30 direct**; Haiku 5.5 tied **16/20**; unsupported declared pairs dropped **12 → 0** (Sonnet) and **17 → 0** (Haiku), at higher token cost ([evaluation](docs/evaluation.md)).
- **Round 3 (agy `gemini-4-neon-high`, small world, 70/90 runs):** zero invented links in either arm; across the 15 matched cells the proxy arms traded ~21–23% more tokens for ~19–22% less wall time ([Round 3 overview](docs/eval-round3-overview.md)).

---

## How it works & integrations

![Karto architecture: read-only write gate, YAML mapper, in-memory Relate graph, viewer, and evidence ledger](docs/architecture.svg)

- **Automatic & deterministic:** reads pass through (with log reads `pods_log`, `query_loki_logs`, and `query_loki_patterns` bounded and redacted); reviewed per-server YAML mappings drive exact normalised joins with full `ToolCall` provenance.
- **Pluggable integrations:** works with Claude Code, Codex, and Antigravity over `stdio` or Streamable HTTP; forwards through `agentgateway` (`/mcp`, `/github-read/mcp`); enforces human-approved fix scopes at `/scoped/mcp` and `/scoped/github` via `karto issue-token` + `scope-check`; supports custom MCP servers via `draft_mapping`; and maps cleanly to a two-actor runtime separation such as `kagent`. See [Integrations](docs/site/integrations.md) and [Live setup](docs/live-setup.md).

![Karto workflow from investigation to verified handoff](docs/workflow.svg)

---

## Tools & named views

Upstream read tools keep their server prefix; writes are refused. Karto adds nine graph and lifecycle tools (`new_session` and `draft_mapping` are in `karto serve` only):

| Tool | Role |
| --- | --- |
| `graph_path` | Shortest cited path (source timestamps, Mermaid, hints, or `alternatives`). |
| `new_session` | Reset the session graph for an unrelated incident while preserving earlier evidence. |
| `fix_scope` | Freeze a digest-verified answer path and restrict reads to its scope (never grants writes). |
| `draft_mapping` | Inspect redacted session samples/schemas or validate an unapproved YAML mapping draft. |
| `handoff_bundle` | Package a local `brief.md`, digest-checked `path_NNNN.rl`, `mcp.json`, and `manifest.json`. |
| `past_routes` | Suggest up to five recurring path shapes from prior runs without exposing old record data. |
| `graph_neighbours` | Depth-2 cited exploration around a record with Mermaid output (excluding `OBSERVED`). |
| `graph_query` | Run guarded read-only Cypher (200-row cap) or one of four named views (`view=...`). |
| `evidence_query` | Cross-run digest-verified record lookup or BM25 full-text search over prior runs (`text=...`). |

Four saved read-only Cypher views (`src/karto/views.py`) run identically via `graph_query(view=...)`, `karto views <name>`, the live viewer **View** menu, and static replay:
`cross-server-links` · `what-each-call-saw` · `unlinked-records` · `change-chain`.

---

## Servers, read-only policy & what is kept

- **Built-in server mappings:** GitHub MCP (`PullRequest`, `Commit`), [Kubernetes MCP](https://github.com/containers/kubernetes-mcp-server) (`Pod`, `ImageTag`, `Event`, `PodLog` metadata, `Application`, `Stage`/`Freight`, `Certificate`, `Volume`/`PVC`, `Policy`), [Grafana MCP](https://github.com/grafana/mcp-grafana) (`Alert`, Prometheus metrics, `LokiLog` metadata), [Hubble MCP](contrib/hubble-mcp/README.md) (flow summaries & policy-denial joins), and [OCI registry MCP](contrib/oci-registry-mcp/README.md) (`ImageTag -> ImageDigest -> Commit`).
- **Write-first read-only policy:** only `read_tools` and un-overridden `readOnlyHint: true` tools pass; writes, drifted schemas, unmapped `Other MCP` tools, and Kubernetes `Secret` objects are refused and recorded as redacted `ToolCall` refusals in `policy.jsonl`.
- **What is kept:** working graphs live in `:memory:` Relate and are discarded on `new_session` or exit; only verified answer paths (`answers.jsonl` + `.rl` exports), join/checked stats, and redacted refusal/scope metadata are written under `evidence/<run_uuid>/`. Raw tool results and raw log text are never retained.

See [Live setup](docs/live-setup.md) for RBAC rules, `writes: deny | hide`, Connections UI, credential scrubbing rules, and `KARTO_DB_KEY` SQLite encryption.

---

## Use it from Claude

Add Karto over `stdio` ([`examples/claude/.mcp.json`](examples/claude/.mcp.json)) or HTTP ([`examples/claude/mcp.http.json`](examples/claude/mcp.http.json)):

```sh
claude mcp add karto -- uv run --directory /path/to/karto karto serve --stdio
# Or against an already running HTTP proxy:
claude mcp add --transport http karto http://127.0.0.1:8000/mcp
```

FastMCP server `instructions` guide the agent automatically to fetch narrowly, call `graph_path`, cite timestamps without claiming causation, and render the returned Mermaid flowchart.

---

## Hand off to a fixing agent

Karto changes nothing upstream. `handoff_bundle` writes `evidence/<run>/handoff/<scope_id>/` (`brief.md`, `path_NNNN.rl`, `mcp.json`, `manifest.json`) so a separate fixer (holding zero upstream credentials from investigation, or holding a human-signed `karto issue-token` for `/scoped/mcp` or `/scoped/github`) can inspect verified evidence read-only through Relate's own MCP server (`relate serve --mcp stdio --read-only`; install via `curl -sSfL https://relatedb.ai/install.sh | bash`, tested with v1.4.0).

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

---

## Design docs & development

- **Docs:** [Spec](<docs/MCP context graph proxy — spec.md>) · [Decisions](docs/decisions.md) · [Concept & roadmap](docs/concept-and-roadmap.md) · [What is kept vs deleted](<docs/Decision what the proxy keeps and what it deletes.md>) · [Credential brokering](docs/credential-brokering.md) · [Graph-scoped gateway access](docs/graph-scoped-gateway-access.md) · [Live setup](docs/live-setup.md) · [Integrations](docs/site/integrations.md)
- **Requirements:** Python 3.12+ and [uv](https://docs.astral.sh/uv/) (`relate-db==1.4.0`, `fastmcp==4.2.6`, `pyyaml==6.0.4`, `pyjwt==2.15.1`, `cryptography==50.0.2`).

```sh
uv sync
uv run pytest -q                        # full suite, including viewer and samples
uv run karto demo --no-viewer --exit    # headless replay, exits 0 on success
uv run karto spike                      # Relate/FastMCP checks with path and latency output
```

**Non-goals:** Karto does not turn arbitrary MCP tools into inferred semantic graphs, emit model-invented runtime edges, share mutable graphs across unrelated incidents, or mutate infrastructure itself.

## License

Licensed under [Apache-2.0](LICENSE).
