# Where Karto fits

Use Karto when an agent must trace exact IDs across several MCP servers, hand verified evidence to another agent, or leave a record that a person can check later. Use another tool when you need search by meaning, an agent that writes on its own, or one graph shared by many users. To see how Karto works with MCP clients, agentgateway, kagent and Relate, read [How Karto fits with other tools](integrations.md).

## Use Karto when

- **Your agent joins records from several servers.** The agent reads from systems such as Kubernetes, Grafana, GitHub, Argo CD or Kargo. You want those records joined by reviewed rules on exact values, such as commit SHAs, image tags and `namespace/name` pairs. You want every link to name the call that produced it.
- **Another agent acts later, with less access.** A person approves a short-lived token for the records on the verified path, such as one pod restart or one pull request. The fixing agent never gets broad cluster or GitHub credentials.
- **Someone checks the answer after the chat ends.** Karto saves every answer path as a single Relate file with a SHA-256 digest. A reviewer can open that exact graph later.

## Use something else when

- **Links depend on meaning, not on IDs.** Karto doesn't use embeddings or similarity. When no exact rule matches, records stay unlinked.
- **You want the investigating agent to make changes.** Karto refuses every upstream write. A change goes through a separate fixing step with an approved token.
- **Many users or agents need one live shared graph.** Each Karto process holds one session graph in memory. For a shared, multi-user graph, use a graph database directly.

## What it costs

- **A mapping per server.** Karto refuses every tool of an unmapped server until you review its reads and add a mapping. See [Mappings](mappings.md).
- **Two kinds of fix.** `karto issue-token` and `scope-check` support Kubernetes pod restarts and GitHub pull requests today.
- **Extra turns on simple questions.** When one upstream read answers the question, the graph adds turns and tokens. See [Evaluation results](evaluation.md).
