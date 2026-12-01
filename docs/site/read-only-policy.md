# Read-only policy

Karto checks every tool call before it forwards the call upstream. It refuses every tool that this policy doesn't allow as a read. A refused call never reaches the upstream server.

## Which tools are reads

On a mapped server, Karto allows a tool as a read only in these cases:

- The server's mapping file lists the tool in `read_tools`.
- The upstream server marks the tool `readOnlyHint: true`, and the mapping file doesn't list it in `write_tools`.

Karto refuses everything else as a write:

- A tool without a `readOnlyHint` annotation, unless `read_tools` lists it.
- A tool in `write_tools`, even when the upstream marks it `readOnlyHint: true`. SQL query tools in Grafana panels are one example.
- A tool whose `readOnlyHint` or input schema changes after Karto first sees it.
- Every tool on a server without a mapping file. No setting allows all tools.
- Resources and prompts from servers without a mapping file, request types that Karto doesn't support such as `completion/complete`, and any upstream tool whose name collides with one of Karto's tools.

## `writes: deny` and `writes: hide`

Set one of these in `proxy.yaml`:

- `writes: deny` is the default. Write tools stay in `tools/list`. A call returns a fixed message: *This proxy is read-only: ... was not sent upstream. To fix something, propose the change to the user.*
- `writes: hide` removes refused write tools from `tools/list`, which makes the prompt shorter. Karto still refuses a direct call in the same way.

Karto records every refusal as a `refused` `ToolCall` record and in `policy.jsonl`. It never records the call's arguments or URIs.

## Log reads

`pods_log`, `query_loki_logs` and `query_loki_patterns` are reads with extra limits:

- They return at most 200 lines by default, and 1,000 at most.
- Karto redacts them before the agent sees them.
- Karto removes their `structuredContent` and `meta` fields.

While a `fix_scope` is active, Karto also limits log queries to pods on the frozen path, and to a Loki `datasourceUid` that the session already used.

## Limits

- **Karto guards only the calls that pass through it.** An agent that holds upstream tokens or shell access can go around Karto. Keep upstream tokens in Karto's environment or in agentgateway, and never in the agent's environment.
- **`readOnlyHint` is the upstream server's claim.** When you review a server on the Connections page, add every tool that can change state to `write_tools`.
