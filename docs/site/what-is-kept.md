# What is kept and what is deleted

**What does Karto save on disk after an investigation, and what does it throw away?**

Karto discards the full in-memory working graph when a session resets or exits, and never writes raw tool payloads or chat transcripts. It keeps only redacted answer paths, join statistics, refusal metadata, and dated `.rl` path subgraphs.

## Kept vs deleted

| Data | Lifetime | Why |
| --- | --- | --- |
| Full working graph (`Pod`, `Alert`, everything mapped) | Discarded on `new_session` or process exit | Avoids stale cluster state masquerading as current truth |
| Raw upstream tool results and chat wording | Never written to disk | Reduces secret exposure and storage growth |
| Answer paths and call citations (`answers.jsonl`, `path_000N.rl`) | Kept per run in `evidence_root/<run_uuid>/` | Preserves dated, digest-verified evidence for review and handoff |
| Hints encountered, including unanswered questions | Kept in redacted `answers.jsonl` | Shows missing links and gaps honestly |
| Checked record and tool-call counts (`checked.json`) | Kept per run (no record keys or payloads) | Summarizes coverage without retaining sensitive data |
| Join statistics per rule (`join_stats.jsonl`) | Kept per run | Tracks which mapping rules matched |
| Refused requests and scope events (`policy.jsonl`) | Kept per run (tool name and reason; never arguments or URIs) | Audits policy enforcement |

## Observations, not current state

The working graph is not a live inventory. Pods restart, alerts clear, and pull requests change state. Every `ToolCall` records `called_at`, and mapped records keep source timestamps such as pod start time or PR merge time. A missing source timestamp stays unknown rather than being guessed from the call time.

When `evidence_query` searches across past runs, it reads a derived local index built from digest-verified path exports. Those results are always dated observations ("linked in run X on date Y"), never a claim about what is running right now.

## Secrets and log redaction

- Kubernetes `Secret` objects are never mapped, regardless of any mapping file.
- Log reads (`pods_log`, `query_loki_logs`, `query_loki_patterns`) are line-bounded, redacted before reaching the agent, and never written to the graph or ledger; only metadata (`PodLog`, `LokiLog` with hashed LogQL) enters the graph.
- All retained evidence passes through the proxy's redactor before writing.

## Limits and what it costs

- **Disk footprint stays small.** History reads are bounded (up to 100 runs, 200 records per JSONL file, 20 path files per run, max 1,000 nodes and 5,000 edges per path subgraph).
- **Retained evidence is still sensitive.** Redaction removes known secret patterns and high-entropy tokens, not every internal identifier; keep `evidence_root` private until reviewed.
- **No automatic whole-session `.rl` merge yet.** Each answer path is saved as its own `path_NNNN.rl` file; merging a full session into one closed `evidence.rl` remains planned future work.
