# Where Karto fits

**When should you put Karto in front of your MCP servers, and when should you use something else?**

Use Karto when an agent must trace exact identifiers across multiple MCP servers, hand a verified subset of evidence to another agent, or leave a digest-checked record for later review. Use another tool when you need semantic search over prose, autonomous writes, or a shared multi-user database.

## Use Karto when

- **You need an exact-key graph across several MCP servers.** Your agent reads from systems like Kubernetes, Grafana, GitHub, Argo CD or Kargo, and you want records joined on reviewed rules (ticket keys, commit SHAs, image tags, namespace/name pairs) with every link citing the call that produced it.
- **Another agent must act later with limited access.** You want a human to approve a short-lived token or handoff bundle scoped strictly to the records on the verified path (for example one pod restart or one pull request) rather than giving the fixer broad cluster or GitHub credentials.
- **Someone needs to verify the chain after the chat closes.** Every answer path is saved as a single-file Relate store with a SHA-256 digest in `answers.jsonl`, so a person or reviewer can reopen the exact subgraph later.

## Use something else when

- **Links depend on meaning rather than exact IDs.** Karto does not use embeddings or fuzzy similarity to connect documents or chat threads; if no exact rule matches, records stay unlinked.
- **You want the investigating proxy to make changes itself.** Karto is strictly read-only on upstream servers. Any write goes through a separate fixing step with an approved scope token.
- **Many concurrent users or agents need one live shared graph.** Each Karto process holds one session graph in memory. For a multi-tenant live graph service, use a shared graph database directly.

## Limits and what it costs

- **Mapping setup per server.** Unmapped servers ("Other MCP") have all tools refused until you review their read tools and add or draft a YAML mapping. See [Mappings](mappings.html).
- **Scoped write support.** Today `karto issue-token` and `scope-check` support Kubernetes pod restarts (`/scoped/mcp`) and GitHub branch/push/PR flows (`/scoped/github`).
- **Token and latency trade-off.** Checking the graph takes extra turns on simple questions where a single upstream read would suffice. See [Evaluation results](evaluation.html).
