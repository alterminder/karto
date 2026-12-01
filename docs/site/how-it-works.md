# How it works

Karto sits between your AI agent and its MCP servers. It forwards reads and refuses writes. While it forwards, it copies selected fields from each result into a session graph and links records that share an exact ID. The agent then asks the graph how two records connect, and gets one path with a source for every link.

![How Karto works](how-it-works.svg)

## Investigation

1. **The agent calls its tools through Karto.** You configure the upstream servers, such as Kubernetes, Grafana and GitHub, in Karto. They can sit behind agentgateway.
2. **Karto checks every call before it goes upstream.** Karto forwards a read with the credentials that Karto or the gateway holds, so the agent never sees your tokens. Karto refuses a write and tells the agent to propose the change instead.
3. **Karto maps each result into the session graph.** Karto returns each read result to the agent unchanged. Log reads are the one exception: Karto cuts them to 200 lines and redacts them first. Karto then extracts the mapped records, such as `Alert`, `Pod`, `ImageTag`, `Commit` and `PullRequest`, and writes them to an in-memory Relate graph.
4. **Reviewed rules link matching values.** Two records from different calls link when a rule finds the same normalised value in both. An image tag that equals a commit SHA is one example. Every link records the tool call that produced it and the rule that matched.
5. **The agent asks the graph.** `graph_path` returns the shortest path between two records, such as `Alert -> Pod -> ImageTag -> Commit -> PullRequest`, with source times and the call behind each link. Karto saves every found path as a `.rl` file, with its SHA-256 digest in `answers.jsonl`.

When a record is missing, `graph_path` returns the part of the path it found and names the read that would fill the gap. The agent doesn't have to guess.

## Named views

Four saved read-only Cypher queries answer common questions about the graph:

- `cross-server-links` lists the links that join rules created.
- `what-each-call-saw` groups each tool call with the records it produced.
- `unlinked-records` lists records with no link, which are the gaps.
- `change-chain` lists image, commit, pull request and GitOps records and the links between them.

The agent runs them with `graph_query(view=...)`. You run them with `karto views <name>`, in the viewer's **View** menu, or offline in the static replay.

## Handoff

When the investigation ends, `fix_scope` freezes the latest answer path for 30 minutes, and `handoff_bundle` writes it to a local folder. A person reviews the folder and signs a short-lived token with `karto issue-token`. A separate fixing agent uses that token for one approved action. See [Hand off a fix with limited access](handoff.md).

## Limits

- **A link is not a cause.** A path shows which records are linked and in what time order. Karto never claims that one record caused another.
- **The graph lasts one session.** Karto drops the session graph when the session resets or the process exits. See [What is kept and what is deleted](what-is-kept.md).
- **Karto costs tokens.** The extra tools, the connection instructions and the `graph_path` calls add to the agent's context. See [Evaluation results](evaluation.md).
