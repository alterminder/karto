# How it works, in plain words

The MCP context graph proxy sits between an agent (Claude or another MCP client) and the MCP servers it reads from (Kubernetes, Grafana, GitHub, directly or through agentgateway). It does three jobs: it lets reads through and refuses writes, it builds a graph of what the agent has seen, and it hands a verified incident path to a separate, tightly limited fixing step.

![How the proxy works](site/how-it-works.svg)

## Part 1: Investigation (the proxy)

1. The agent asks Kubernetes, Grafana and GitHub for information. The requests go through the proxy.
2. The proxy checks every call before it is sent. A read goes on, with credentials the proxy attaches itself (or, for GitHub behind the gateway's `/github-read/mcp` route, credentials the gateway injects — CB-13), so the agent never holds an upstream token. A write is refused with a message that tells the agent to propose the change instead. GitHub reads are limited to the configured repositories.
3. The answer goes back to the agent unchanged. The proxy also keeps a redacted copy and turns it into graph records (Pod, Commit, PullRequest, Alert, ImageTag, Event, ...) in an embedded Relate graph. Reviewed mapping rules decide which records link to which, and every edge cites its source call, the rule that made it, and how the values matched. The graph lives for one session.
4. The agent calls `graph_path` and gets a chain such as `Alert -> Pod -> ImageTag -> Commit -> PullRequest`, with the source times and the Kubernetes Events attached to the Pod. The answer says what is linked and in what time order. It never claims a cause.
5. Every answer path is saved in an evidence ledger with a SHA-256 digest. The viewer (port 8765) draws it, and `graph_neighbours`, `graph_query` and `evidence_query` explore the same session graph and earlier runs.

Four named views answer the recurring questions about that graph: `cross-server-links` (edges made by join rules), `what-each-call-saw` (each call with the records it observed), `unlinked-records` (the data gaps) and `change-chain` (image, commit, PR and GitOps records). Each is one saved read-only Cypher statement. The agent runs them with `graph_query(view=…)`, a person with `karto views <name>` over a recorded run or the viewer's **View** select; the static replay carries the same views offline. Every surface shows the Cypher text next to the records it selects. MCP, CLI and live viewer queries return at most 200 rows: the live viewer labels truncated results "Partial: first N results", the CLI prints a partial-result warning, and MCP sets `truncated: true`. Static replay views are precomputed without this row cap.

## Part 2: Handoff ("fix it")

1. `fix_scope` freezes the latest answer as the fix scope for 30 minutes, and refuses unless that latest answer found a path. From then on the agent may read only the exact records on that path and their reviewed dependencies (such as the pull request's changed files).
2. The agent writes a proposal for a person: what to change and why, the exact commands, the risks, what to verify, and a plain statement that nothing was written.
3. `handoff_bundle` writes a local folder: `brief.md`, the digest-verified path file, a read-only Relate MCP config for the fixer, and a manifest with the SHA-256 of every file.

## Part 3: The fix (a separate agent, outside the proxy)

1. A person approves and runs `karto issue-token`. It signs a short-lived token (at most 15 minutes) that lists the path's resources and derived action targets (for example a Deployment derived from a path Pod), with only the explicitly approved actions. The proxy itself never signs tokens and never writes.
2. The fixing agent calls tools through agentgateway's scoped routes (`/scoped/mcp` for Kubernetes, `/scoped/github` for GitHub). A checker next to the gateway (`scope-check`) compares every call's arguments with the token. Anything outside the scope is refused: a pod restart consumes the token (single use), and GitHub fixes allow at most one pull request per scope (and refuse pushes that would reset executable or symlink file modes).
3. For GitHub, the gateway exchanges that token at the fixer issuer for a short-lived GitHub App token, so the fixing agent never sees a GitHub credential. It can create a branch, push and open a pull request. It cannot merge or push to `main`.

## What the proxy does not do

- It does not decide the cause of an incident; a path is a link, not proof.
- It does not write to any system, mint tokens or run fixes.
- It does not keep the graph after the session; only the evidence ledger and saved paths stay.
