# Karto documentation

Start with the [project README](../README.md). The user guide in `site/` is also published at [karto.im/docs](https://karto.im/docs/index.html).

## User guide (`site/`)

| Page | What it answers |
| --- | --- |
| [Quickstart](site/quickstart.md) | How do I run the demo and connect Karto to my agent? |
| [How it works](site/how-it-works.md) | What happens to each tool call? |
| [Where Karto fits](site/where-karto-fits.md) | When should I use Karto, and when something else? |
| [What is kept and deleted](site/what-is-kept.md) | What stays on disk after an investigation? |
| [Handing off a fix](site/handoff.md) | How does a separate agent fix something with limited access? |
| [Integrations](site/integrations.md) | Which clients, gateways and runtimes does it work with? |
| [Tools](site/tools.md) | Which MCP tools does the agent get? |
| [Mappings](site/mappings.md) | How do I map a new MCP server? |
| [Read-only policy](site/read-only-policy.md) | Which calls pass and which are refused? |
| [Evaluation results](site/evaluation.md) | Does it help, and what does it cost? |

## Operating Karto

- [Live cluster setup](live-setup.md): local Kubernetes profile, `karto serve`, agentgateway, RBAC, Connections page, credentials and encryption.
- [`try-it.html`](try-it.html): pick your setup and get the exact commands.

## Design (`design/`)

- [Specification](design/spec.md): the full system spec.
- [Decisions](design/decisions.md): the architecture decision log.
- [What the proxy keeps and deletes](design/what-is-kept-decision.md): the reasoning behind the retention rules.
- [Concept and roadmap](design/concept-and-roadmap.md): the problem, the value and what comes next.
- [Credential brokering](design/credential-brokering.md): how the agent never holds upstream credentials.
- [Graph-scoped gateway access](design/graph-scoped-gateway-access.md): scope tokens and the `scope-check` sidecar.

## Research (`research/`)

- [Evaluation log](research/evaluation-log.md): full method and raw results for every round.
- [Round 3 overview](research/eval-round3-overview.md): the Gemini round in short.
