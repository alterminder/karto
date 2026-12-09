<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/karto-hero-dark.png">
  <img src="docs/assets/karto-hero-light.png" alt="Karto: every tool call, mapped. An agent on top, Karto in the middle building a graph from each call, MCP servers below, and a ledger of Relate snapshots on the side." width="100%">
</picture>

<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/karto-logo-dark.svg">
    <img src="docs/assets/karto-logo-light.svg" alt="" width="28" height="33" align="absmiddle">
  </picture>
  Karto
</h1>

**MCP context graph proxy.** Your agent reads from GitHub, Kubernetes and Grafana. Karto links what it saw into one graph, with a source for every link.

[![image](https://github.com/alterminder/karto/actions/workflows/image.yml/badge.svg)](https://github.com/alterminder/karto/actions/workflows/image.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](pyproject.toml)
[![License: Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

[Website](https://karto.im) · [Watch a replay](https://karto.im/replay.html?scenario=01-bad-deploy-5xx) · [Ways to try](#ways-to-try-karto) · [Documentation](#documentation)

</div>

## The problem

During an incident an agent calls four or five MCP servers. Grafana returns the alert, Kubernetes the pod, the registry the image, GitHub the commit and pull request. None of them say how their records connect, so the agent connects them in its head. Those guesses read like facts, and once the chat closes nothing is left to check.

## How Karto helps

Karto is an MCP proxy that sits in front of your MCP servers.

1. **Reads pass, writes are refused.** Every read goes upstream and comes back to the agent unchanged. Every write is refused. The agent never holds your upstream tokens.
2. **Records link only on exact IDs.** Reviewed YAML mappings turn each result into records (`Pod`, `Commit`, `Alert`, ...). Two records link only when they share an exact value, such as an image tag that equals a commit SHA. No model builds the graph, and nothing is guessed.
3. **Answers come with sources.** The agent calls `graph_path` and gets one chain instead of five JSON blobs. Each link names the tool call it came from. The answer is saved with a SHA-256 digest, so a person or another agent can check it after the chat ends.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/karto-architecture-dark.svg">
  <img src="docs/assets/karto-architecture-light.svg" alt="The AI agent talks MCP to Karto. Karto forwards reads to the MCP servers, maps each result into a session graph, answers graph_path queries from it, and saves answer paths to the evidence ledger." width="100%">
</picture>

Here is what the agent gets back when it asks *"which change is behind this alert?"*:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/karto-answer-path-dark.svg">
  <img src="docs/assets/karto-answer-path-light.svg" alt="Answer path: alert CheckoutHigh5xx fired on pod checkout-7f9c, which runs image tag 1c1c15b, built from commit 1c1c15b, merged via pull request #42." width="100%">
</picture>

The path shows that these records are linked and in what order. It does not claim that one caused another.

## Beyond incidents

Nothing in the graph is specific to SRE. Node types and join rules come from mapping files, so Karto works with any MCP server whose read tools return structured results with stable IDs. Some chains it could link:

- **Bug triage:** Sentry issue → release → commit → Jira ticket
- **Customer accounts:** Stripe customer → HubSpot deal → support ticket
- **Supply chain:** CVE → package version → container image

The mappings that ship today cover GitHub, Kubernetes, Grafana, Hubble and OCI registries. For another server, have your agent call `draft_mapping`, then review and approve the YAML. See [Map a new MCP server](docs/site/map-a-new-server.md). Joins need exact matching values, so tools that return free text give Karto nothing to link.

## Ways to try Karto

Each option works on its own. Start with the first one that fits.

**1. Watch a recorded replay** (browser only)
1. Open the [replay gallery](https://karto.im/scenarios.html).
2. Pick any of the 10 recorded incidents.

**2. Run the scripted demo** (needs [uv](https://docs.astral.sh/uv/); no cluster, no API key)
1. `uvx --from git+https://github.com/alterminder/karto karto demo`
2. Open <http://127.0.0.1:8765> to watch three scripted questions build the graph (ending on `Event → Pod → ImageTag`; switch to **Full graph** or **Incidents** to see the `Alert → Pod → ImageTag → Commit → PullRequest` chain).
3. Optional: add `--scenario homelab` to replay redacted captures from a real cluster, or `--fixer` to run the full investigate-to-fix loop.

**3. Ask your own agent on demo data** (needs uv and Claude Code or any MCP client)
1. Start Karto on the demo fixtures:
   `uvx --from git+https://github.com/alterminder/karto karto serve --http`
2. Open <http://127.0.0.1:8765> in your browser so you can watch the graph build live.
3. Connect your agent to `http://127.0.0.1:8000/mcp` (for Claude Code: `claude mcp add --transport http karto http://127.0.0.1:8000/mcp`), start it, and ask: *"Which change is behind the CheckoutHigh5xx alert?"*
4. Watch the path appear live at <http://127.0.0.1:8765>, where each link cites the tool call it came from (the agent also returns a portable Mermaid block for tickets or docs). Prefer stdio? Use `claude mcp add karto -- uvx --from git+https://github.com/alterminder/karto karto serve --stdio`.

**4. Investigate your own cluster** (needs Docker Desktop and kind, k3d or Docker Desktop Kubernetes)
1. Optional, to add GitHub: `export GITHUB_PERSONAL_ACCESS_TOKEN=...` and `export KARTO_REPOSITORY=owner/name`
2. From a checkout: `docker compose --profile k8s up`
3. Connect your agent to `http://127.0.0.1:8000/mcp` and open <http://127.0.0.1:8765>.

For minikube (needs a kubeconfig flatten step), EKS, GKE, AKS or native Linux, see [Run Karto against your cluster](docs/site/run-on-your-cluster.md).

**5. Check saved evidence** (needs a checkout)
1. `uv run karto verify-evidence samples/answers.jsonl samples/incident_path.rl`

Other MCP clients and Docker: see the [Quickstart guide](docs/site/quickstart.md), [Connect your agent](docs/site/connect-your-agent.md), or the [path picker](https://karto.im/try.html).

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/replay-hero-01-1440-dark.png">
  <img alt="Karto viewer showing a linked Alert, Pod, ImageTag, Commit and PullRequest path, each link citing its tool call" src="docs/assets/replay-hero-01-1440-light.png">
</picture>

## Features

| | |
| --- | --- |
| **Read-only by default** | Only reviewed read tools pass. Writes, unmapped tools and Kubernetes `Secret` reads are refused and logged. |
| **Exact-ID links** | Records join on reviewed rules (commit SHA, image tag, namespace/name). No embeddings, no fuzzy matching. |
| **Cited answers** | `graph_path`, `graph_neighbours` and `graph_query` return paths where each link names its source call, with a Mermaid diagram. |
| **Evidence that lasts** | Each answer path is saved as a single-file [Relate](https://github.com/relatedb/relate) store with a SHA-256 digest. Raw tool results are never written to disk. |
| **Safe handoff** | `fix_scope` and `handoff_bundle` give a separate fixing agent only the verified path. A person signs a short-lived token for one approved action. |
| **Your own servers** | Ships with mappings for GitHub, Kubernetes (with Argo CD and Kargo), Grafana, Hubble and OCI registries. Add others with `draft_mapping`. |

Works with Claude Code, Codex, Antigravity and any MCP client over `stdio` or Streamable HTTP. Runs on its own or behind [agentgateway](https://github.com/agentgateway/agentgateway). See [How Karto fits with other tools](docs/site/integrations.md).

## How Karto uses Relate

Karto stores its graph in [Relate](https://github.com/relatedb/relate), an embedded graph database you query with Cypher. It uses two modes, one for each job:

- **Mode:** in memory for the working graph (`relate.connect(":memory:")`), and single file for evidence (one `.rl` file per verified answer path).
- **Why in memory:** the session graph is built from raw upstream tool results (pods, alerts, commits). Keeping it in memory means none of that data is written to disk, and it is dropped when the session ends.
- **Why single file:** an answer path must outlive the chat and be checkable by someone else. One file gets one SHA-256 digest, can be attached to a ticket or handed to a fixing agent, and opens read-only with Relate's own MCP server (`relate serve --mcp stdio --read-only`), with no Karto running. A directory store would need a digest per file and is harder to hand over.
- **What the graph models:** nodes are infrastructure records (`Alert`, `Pod`, `ImageTag`, `Commit`, `PullRequest`, `Event`, ...) and the `ToolCall` that fetched each one. Edges are exact-ID joins (for example `Alert -FIRED_ON-> Pod`), each carrying the `call_ids` it came from, plus `OBSERVED` edges that tie every record to its tool call.

## Where the data lives

| What | Path | In git? |
| --- | --- | --- |
| Sample evidence store | [`samples/incident_path.rl`](samples/incident_path.rl) (digest in [`samples/SHA256SUMS`](samples/SHA256SUMS), answer record in [`samples/answers.jsonl`](samples/answers.jsonl)) | Yes |
| Evidence from your runs | `evidence/<run_uuid>/path_NNNN.rl` plus `answers.jsonl` and `calls.jsonl` (set by `evidence_root` in [`proxy.yaml`](proxy.yaml)) | No, ignored |
| Session graph | Process memory only | Never on disk |

Check the sample: `uv run karto verify-evidence samples/answers.jsonl samples/incident_path.rl`

## Documentation

| Topic | Read |
| --- | --- |
| Get started | [Quickstart](docs/site/quickstart.md) · [Where Karto fits](docs/site/where-karto-fits.md) · [How it works](docs/site/how-it-works.md) · [How Karto fits with other tools](docs/site/integrations.md) |
| Guides | [Connect your agent](docs/site/connect-your-agent.md) · [Run against your cluster](docs/site/run-on-your-cluster.md) · [Put Karto behind agentgateway](docs/site/behind-agentgateway.md) · [Map a new MCP server](docs/site/map-a-new-server.md) · [Hand off a fix](docs/site/handoff.md) |
| Reference | [Tools](docs/site/tools.md) · [CLI](docs/site/cli.md) · [Configuration](docs/site/configuration.md) · [Mappings](docs/site/mappings.md) · [Read-only policy](docs/site/read-only-policy.md) |
| Trust it | [What is kept and deleted](docs/site/what-is-kept.md) · [Evaluation results](docs/site/evaluation.md) · [Security policy](SECURITY.md) |

Full index: [docs/README.md](docs/README.md).

## Development

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run pytest -q
uv run karto demo --no-viewer --exit   # headless demo, exits 0 on success
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for tests, docs and mappings. Report security problems as described in [SECURITY.md](SECURITY.md).

## License

[Apache License 2.0](LICENSE). The optional `relate-viz` extra pulls in `neo4j-viz`, which is GPL-3.0; without it the build stays Apache-2.0.
