# Tools the agent gets

**What MCP tools does Karto expose to the agent?**

Alongside the read-only tools forwarded from your mapped upstream servers, Karto adds nine graph, evidence and handoff tools. (`new_session` and `draft_mapping` are available in `karto serve` only.)

## Investigation and graph tools

| Tool | What it does |
| --- | --- |
| `graph_path` | Finds a shortest path between two records with source-call citations, time order and a Mermaid diagram, or returns a partial chain and hints on what is missing. Equal-hop ties prefer running-image lineage; `alternatives` lists other end keys at the same shortest depth. |
| `graph_neighbours` | Explores links around a record to depth two, with source-call citations and Mermaid, excluding `OBSERVED` provenance edges. |
| `graph_query` | Runs one guarded read-only Cypher statement in a timeout-bounded worker (at most 200 rows), or takes `view="..."` to run one of the four named views and return its Cypher text alongside the rows. |
| `past_routes` | Suggests up to five past route shapes and their frequencies from saved ledgers, without exposing old record keys or reviving stale state. |
| `evidence_query` | Searches across digest-verified past runs by record key, or with `text="..."` runs a BM25 full-text search over saved summaries, hints and handoff briefs. Results are dated observations, never current state. |
| `new_session` | Resets the working graph for an unrelated incident while keeping saved evidence and active upstream settings. |

## Named views (`graph_query(view=...)`)

Four saved read-only Cypher views answer common inspection questions across the MCP tool, `karto views` CLI, live viewer and static replay:

- `cross-server-links`: edges created by cross-call join rules, with their end nodes.
- `what-each-call-saw`: each tool call grouped with the records it observed.
- `unlinked-records`: records with no edge other than `OBSERVED` (the data gaps).
- `change-chain`: change-lineage records (`ImageTag`, `Commit`, `PullRequest`, `Freight`, `Stage`, `Application`) and the edges among them.

## Handoff and mapping tools

| Tool | What it does |
| --- | --- |
| `fix_scope` | Freezes or re-checks a 30-minute scope around the latest digest-verified answer path, narrowing allowed proposal reads without granting any writes. |
| `handoff_bundle` | Packages an active scope's `brief.md`, verified `path_NNNN.rl`, read-only Relate `mcp.json` and SHA-256 `manifest.json` locally. |
| `draft_mapping` | Returns redacted session samples and read schemas for a server, or validates an inactive YAML mapping draft for a person to review and approve in Connections. |

## Limits and what it costs

- **Read-only enforcement.** `graph_query` runs `EXPLAIN` first and refuses any statement whose plan is not a pure read, along with multi-statement inputs, admin/metadata calls, `LOAD CSV` and unlisted `CALL` procedures.
- **200-row cap.** Live MCP, CLI and viewer queries return at most 200 rows and mark truncated results explicitly (`truncated: true` in MCP, partial warning in CLI/viewer). Static replay views are precomputed without this cap.
- **Prompt budget.** Exposing proxy tools and initialize instructions adds to the prompt token budget compared with calling upstream servers directly.
