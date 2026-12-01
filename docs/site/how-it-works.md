# How it works

**How does Karto turn separate MCP tool calls into one verified graph?**

Karto sits between your AI agent and its MCP servers. It forwards read calls, refuses write calls, maps selected fields from each response into an in-memory Relate graph, joins records that share exact IDs, and exports every answer path with a SHA-256 digest.

![How Karto works](how-it-works.svg)

## 1. Investigation through the proxy

1. **The agent calls upstream tools through Karto.** Upstream servers such as Kubernetes, Grafana and GitHub are configured behind the proxy (directly or behind `agentgateway`).
2. **Every call is checked before it goes upstream.** Read tools pass through with credentials attached by the proxy or gateway so the agent never holds your tokens. Write tools are refused with a message telling the agent to propose the change instead.
3. **Responses are mapped into a session graph.** Karto returns the upstream read response to the agent (with log reads bounded and redacted), extracts mapped node types (`Alert`, `Pod`, `ImageTag`, `Commit`, `PullRequest`, `Event`, and GitOps or user-declared types), and writes them into an embedded `:memory:` Relate store.
4. **Reviewed rules link matching keys.** Records from different servers join when a reviewed rule finds the same normalised key in both, such as an image tag and a commit SHA, or an alert's namespace plus pod name. Every link records the source tool call ID and rule.
5. **The agent queries the graph.** Calling `graph_path` returns a shortest path such as `Alert -> Pod -> ImageTag -> Commit -> PullRequest` with source timestamps and call citations. Each found path is saved as a `.rl` file with a SHA-256 digest in `answers.jsonl`.

## 2. Named views

Four saved read-only Cypher views (`cross-server-links`, `what-each-call-saw`, `unlinked-records`, `change-chain`) answer common inspection questions. They run in `graph_query(view=...)`, in the `karto views` CLI, in the live viewer's **View** select, and offline in the static replay.

## 3. Handoff to a fixing step

When an investigation finishes, `fix_scope` freezes the latest verified path for 30 minutes and `handoff_bundle` writes a local directory (`brief.md`, verified `path_NNNN.rl`, read-only Relate `mcp.json`, and `manifest.json`). A person approves and runs `karto issue-token` to mint a short-lived scoped token for a separate fixing agent. See [Handing off with limited access](handoff.html).

## Limits and what it costs

- **Links are not proof of cause.** A path records what was observed and when; it never claims one record caused an incident.
- **Session-scoped.** The working graph lives in memory and is discarded when the session resets or the process exits. See [What is kept and what is deleted](what-is-kept.html).
- **Proxy overhead.** Karto adds tool schemas, initialize instructions and `graph_path` calls to the agent's context. See [Evaluation results](evaluation.html).
