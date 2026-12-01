# Tools the agent gets

The agent sees each mapped upstream read tool under its server prefix, such as `kubernetes_pods_get`. Karto refuses write tools. Karto also adds the ten tools below. `new_session` and `draft_mapping` exist only in `karto serve`.

## Graph tools

| Tool | What it does |
| --- | --- |
| `graph_path` | Finds the shortest path between two records. Returns each link's source call, the source times and a Mermaid diagram. When no full path exists, it returns the part it found and hints about the missing reads. When several paths have the same length, it prefers the one through the running image, and `alternatives` lists the other end records. |
| `graph_neighbours` | Lists the records up to two links away from one record, with source calls and a Mermaid diagram. It skips `OBSERVED` links, which only connect a call to its records. |
| `graph_query` | Runs one read-only Cypher statement and returns at most 200 rows. With `view="..."`, it runs a named view and returns the view's Cypher next to the rows. |
| `past_routes` | Lists up to five path shapes from earlier runs, with how often each occurred. It never returns old record keys. |
| `evidence_query` | Searches the digest-verified paths of earlier runs by record key. With `text="..."`, it runs a full-text search over saved summaries, hints and handoff briefs. Results are dated observations, not current state. |
| `new_session` | Starts a new, empty session graph for an unrelated incident. The evidence ledger and the upstream settings stay. |

## Named views

Pass one of these names to `graph_query(view=...)`. The same views run with `karto views <name>`, in the viewer's **View** menu and in the static replay.

| View | What it returns |
| --- | --- |
| `cross-server-links` | Links that join rules created, with the records at both ends. |
| `what-each-call-saw` | Each tool call with the records it produced. |
| `unlinked-records` | Records whose only link is `OBSERVED`. These are the gaps. |
| `change-chain` | `ImageTag`, `Commit`, `PullRequest`, `Freight`, `Stage` and `Application` records and the links between them. |

## Handoff and mapping tools

| Tool | What it does |
| --- | --- |
| `fix_scope` | Freezes the latest verified answer path for 30 minutes, or checks the frozen scope again. While the scope is active, Karto allows only reads of the path's records. It never allows a write. |
| `action_check` | After a fixing agent restarts a Deployment, checks with reads only that a new pod of that Deployment is ready, has not restarted, and has no new `OOMKilled`, `BackOff` or `CrashLoopBackOff` events. It works only while a `fix_scope` with a restart target is active. |
| `handoff_bundle` | Writes the active scope's `brief.md`, the verified `path_NNNN.rl`, a read-only Relate `mcp.json` and a SHA-256 `manifest.json` to a local folder. |
| `draft_mapping` | Returns redacted samples and input schemas for a server. With `yaml_text`, it checks a draft mapping for a person to approve. |

## Limits

- **`graph_query` is read-only.** Karto runs `EXPLAIN` first and refuses any statement whose plan writes. It also refuses multiple statements, admin and metadata calls, `LOAD CSV` and `CALL` procedures that aren't on its list.
- **At most 200 rows.** MCP, CLI and viewer queries stop at 200 rows. MCP marks a cut-off result with `truncated: true`, and the CLI and viewer show a warning. The static replay computes its views ahead of time, without this limit.
- **More context.** Karto's tools and connection instructions add to the agent's prompt, compared with calling the upstream servers directly.
