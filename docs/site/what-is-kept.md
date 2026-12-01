# What is kept and what is deleted

Karto drops the session graph when a session resets or the process exits. It never writes raw tool results or chat text to disk. Each run keeps only redacted answer paths, counts, join statistics and refusal records, in `<evidence_root>/<run_uuid>/`.

## What Karto keeps

| Data | Where | Why Karto keeps it |
| --- | --- | --- |
| Answer paths and the calls behind each link | `answers.jsonl` and `path_NNNN.rl` | A person or a fixing agent can check the evidence later. |
| Hints, including questions that found no path | `answers.jsonl`, redacted | The gaps stay visible. |
| Counts of checked records and tool calls | `checked.json`, without keys or payloads | It shows coverage without keeping sensitive data. |
| How often each join rule matched | `join_stats.jsonl` | It shows which mapping rules work. |
| Refused calls and scope events | `policy.jsonl`, with the tool name and the reason, never the arguments | It records what the read-only policy blocked. |

## What Karto deletes

| Data | When |
| --- | --- |
| The session graph: every mapped `Pod`, `Alert` and other record | On `new_session` or when the process exits. An old graph would pass stale cluster state off as current. |
| Raw tool results and chat text | Never written to disk, which limits secret exposure and disk use. |

## A path is an observation, not current state

Pods restart, alerts clear and pull requests change. Each `ToolCall` record keeps its `called_at` time, and each mapped record keeps its source time, such as a pod's start time or a pull request's merge time. When the source has no time, the time stays unknown. Karto doesn't fill it in from the call time.

`evidence_query` searches past runs through a local index of digest-verified paths. Its results are dated observations, such as "linked in run X on date Y". They never describe what is running now.

## Secrets and logs

- Karto never maps a Kubernetes `Secret`, whatever a mapping file says.
- Karto cuts log reads (`pods_log`, `query_loki_logs` and `query_loki_patterns`) to a line limit and redacts them before the agent sees them. Log lines never reach the graph or the ledger. Only metadata does: `PodLog` and `LokiLog` records with a hash of the query.
- Everything that Karto keeps passes through its redactor first.

## Limits

- **Disk use stays small.** History reads are capped at 100 runs, 200 records per JSONL file, 20 path files per run, and 1,000 records and 5,000 links per path.
- **Kept evidence can still be sensitive.** Redaction removes known secret patterns and long random-looking strings. It doesn't remove every internal name. Keep `evidence_root` private until someone reviews it.
- **Each answer path is its own file.** Karto doesn't merge a whole session into one `.rl` file yet.
