# Decision: what the proxy keeps and what it deletes

## Decision

Discard the full working graph at incident reset or process end. Keep redacted answer paths, the calls behind each hop and join statistics as dated evidence in a per-run ledger. Redacted mutable records on a path are retained as observations, never as current state. `evidence_query` is built over a derived index of digest-verified per-run paths; it does not merge the graphs. A per-session `evidence.rl` (merged from that session's path files at session close, one writer) remains planned; there is no shared cross-session store. A content-addressed commit/image cache is separate future work; PR metadata is mutable.

The distinction is a record of what was observed at a given time versus a claim about what is true now. Keeping a dated trace does not make it a live inventory.

## Why the working graph is deleted

- **Staleness.** Pods restart, alerts resolve and branches move. An incident may last longer than a few minutes; its session label guarantees no freshness. Source/observation times remain evidence, and live state must be checked before a proposal.
- **Partial coverage.** One agent/proxy process accumulates one investigation, including follow-up questions. A missing edge means the agent did not fetch enough, not that no relation exists. An unrelated incident resets the graph; all HTTP clients of a process share it (see [incident lifecycle](../README.md#per-incident-sessions)).
- **Data retention and trust.** Results may hold configuration and credentials. Retaining a graph creates access-control, retention and poisoning obligations. Only reviewed, redacted answer slices persist.
- **Operations.** An in-memory graph needs no shared graph service or growing current-state cache. Relate holds the whole graph in RAM.

## Time in the graph

The working graph is not temporal: the proxy sees fetched records, not continuous changes, and cannot know when a fact stops being true. Every ToolCall records `called_at`; mapped source timestamps record merge, pod start or alert active-since times. A missing source time is unknown, not inferred from the call time.

`evidence_query` can find dated answer paths for a record across runs, for
example a PR linked to staging in one run and prod in another. It describes
those observations, not present state.

## What is kept, and why it is safe

| Data | Where / lifetime | Status |
| --- | --- | --- |
| Answer paths with provenance, including redacted mutable records | Per-run JSONL and `path_000N.rl`, retained as dated observations | Built |
| Join statistics and refusal/scope/session metadata | Per-run ledger | Built |
| Full working graph | Discarded at incident reset/process end | Built |
| Raw results and final chat wording | Never written by the proxy | Built |
| `evidence_query` | Derived index of verified paths, rebuilt from per-run ledgers at startup | Built |
| Hints, checked counts and route shapes | Per-run ledger; route shapes contain no record identities | Built |
| Per-session `evidence.rl` | One store per run, merged from its path files at session close, then hashed | Planned |
| Content-addressed commit/image cache; whole-graph snapshots | Separate later design | Planned |

[What is kept](../README.md#what-is-kept) and the [spec ledger schema](<MCP context graph proxy — spec.md#evidence-ledger>) are the canonical inventory. Evidence is redacted before writing; it is still sensitive data, not a promise that all retained text is harmless.

## Relation to Neo4j's context graph

Neo4j's [context graph article](https://neo4j.com/blog/agentic-ai/what-is-context-graph/) distinguishes three memory layers:

| Layer | In this proxy |
| --- | --- |
| Short-term memory | Working graph, discarded on reset/process end |
| Reasoning memory / decision traces | Answer-path evidence ledger, kept |
| Long-term memory | Dated paths are searchable across runs; shared graph storage and a content cache remain planned |

The trace layer uses portable Relate files. Querying saved traces does not revive mutable state as current; every trace must retain its date, mapping revision and schema version. The earlier ambition to put `evidence.rl` in v1 did not ship and is no longer a completed checkbox or the first add-back.

## Consequences and open questions

- Agent-supplied `question` is data, not evidence or an instruction. The proxy cannot see the final chat answer and does not save it.
- A kept path can be handed to another evidence reader. The canonical [handoff gate](../README.md#hand-off-to-a-fixing-agent) copies privately, verifies that copy against a trusted ledger and serves the same copy read-only. A digest proves integrity relative to the ledger, not authorization; someone who can rewrite both can forge the pair.
- Proposal-only v1 writes nothing upstream. Re-check live state before proposing a fix; evidence cannot authorize a write.
- Future cross-session queries must phrase results as observations and allow filtering by `mapping_rev` and `schema_version`.

Open questions:

- [ ] Retention period and access control for retained evidence.
- [x] `evidence.rl` concurrency: one file per session, written once by its own process at close, so no shared writer (Relate refuses a second writable open). Cross-session search stays in the derived index.
- [ ] Whether the software factory's Run Ledger should import traces later.

See the [decision log](decisions.md) for the dated implementation history.

## Sources

- [Neo4j: What is a context graph?](https://neo4j.com/blog/agentic-ai/what-is-context-graph/)
- [Graphiti](https://github.com/getzep/graphiti)
- [Relate limitations](https://github.com/relatedb/relate/blob/main/docs/limitations.md)
