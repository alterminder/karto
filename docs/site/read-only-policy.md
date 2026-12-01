# Read-only policy

**How does Karto prevent an investigating agent from modifying production systems?**

Karto checks every tool call before forwarding it upstream and refuses any tool that is not explicitly permitted as a read. Write tools are never sent to upstream servers.

## Write-first classification

For a mapped server, a tool is allowed as a **read** only when:

- Its server's mapping file lists it in `read_tools`, **or**
- The upstream server marks it `readOnlyHint: true` **and** the mapping does not override it in `write_tools`.

Everything else is classified as a **write** and refused:

- Tools with no `readOnlyHint` annotation (unless listed in `read_tools`).
- Tools listed in `write_tools` (even if marked `readOnlyHint: true` upstream, such as SQL panel query tools).
- Tools whose `readOnlyHint` or input schema changes mid-session after first seen.
- Every tool on an unmapped server ("Other MCP")—there is no "allow all" switch.
- Resources and prompts from unmapped servers, unsupported request types such as `completion/complete`, and any upstream tool colliding with Karto's own tool names.

## `writes: deny` vs `writes: hide`

In `proxy.yaml`:

- `writes: deny` (default) keeps write tools visible in `tools/list` and refuses calls with a fixed message (*This proxy is read-only: ... was not sent upstream. To fix something, propose the change to the user.*).
- `writes: hide` removes refused write tools from `tools/list` to shrink prompt size, while still refusing direct calls identically.

Every refusal is recorded as a `refused` `ToolCall` node and logged in `policy.jsonl` without echoing arguments or URIs.

## Log read bounds and active `fix_scope`

Unlike other reads, `pods_log`, `query_loki_logs` and `query_loki_patterns` are line-bounded (default 200 lines, cap 1,000), redacted before reaching the agent, and stripped of secondary channels (`structuredContent`, `meta`). When `fix_scope` is active, log queries are further restricted to pods on the frozen path and to a `datasourceUid` already observed in the session.

## Limits and what it costs

- **Proxy boundary only.** Karto enforces read-only policy on calls routed through it; an agent that already holds raw upstream tokens or host shell access could bypass the proxy.
- **Credentials stay out of the agent.** Keep upstream tokens in Karto's environment or behind `agentgateway`, and never pass raw credentials into the agent's environment.
- **Read-only hints are upstream claims.** Always confirm unannotated or side-effecting tools in `write_tools` during **Connections** review.
