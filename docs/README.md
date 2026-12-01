# Karto documentation

Start with the [project README](../README.md). The user guide in `site/` is also published on the [Karto website](https://karto.im/docs/index.html).

## Get started

- [Quickstart](site/quickstart.md): run the demo and connect Karto to Claude Code.

## Guides

| Guide | Use it to |
| --- | --- |
| [Connect Karto to your agent](site/connect-your-agent.md) | Add Karto to any MCP client over stdio or HTTP. |
| [Run Karto against your cluster](site/run-on-your-cluster.md) | Point Karto at Kubernetes, GitHub and Grafana. |
| [Put Karto behind agentgateway](site/behind-agentgateway.md) | Keep upstream credentials in the gateway. |
| [Manage connections and credentials](site/connections-and-credentials.md) | Change servers on the Connections page and encrypt stored tokens. |
| [Map a new MCP server](site/map-a-new-server.md) | Have your agent draft a mapping, then approve it. |
| [Hand off a fix with limited access](site/handoff.md) | Give a separate agent one approved action. |

## Reference

- [Tools the agent gets](site/tools.md)
- [CLI reference](site/cli.md), generated from the CLI
- [Configuration](site/configuration.md): every `proxy.yaml` setting
- [Mappings](site/mappings.md): the mapping file format
- [Read-only policy](site/read-only-policy.md)
- [`try-it.html`](try-it.html): pick your setup and get the exact commands

## Concepts

- [How it works](site/how-it-works.md)
- [Where Karto fits](site/where-karto-fits.md)
- [What is kept and what is deleted](site/what-is-kept.md)
- [How Karto fits with other tools](site/integrations.md)
- [Evaluation results](site/evaluation.md)

## Design notes (`design/`)

These are the working notes behind Karto. They record decisions and history, so some details may be older than the code.

- [Specification](design/spec.md)
- [Decisions](design/decisions.md)
- [What the proxy keeps and deletes](design/what-is-kept-decision.md)
- [Concept and roadmap](design/concept-and-roadmap.md)
- [Credential brokering](design/credential-brokering.md)
- [Graph-scoped gateway access](design/graph-scoped-gateway-access.md)

## Research (`research/`)

- [Evaluation log](research/evaluation-log.md): the full method and raw results for every round.
- [Round 3 overview](research/eval-round3-overview.md): the Gemini round in short.
