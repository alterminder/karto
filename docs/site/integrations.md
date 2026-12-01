# How Karto fits with other tools

Karto speaks standard MCP. It can sit in front of your MCP servers directly or behind agentgateway. It stores evidence in Relate files. It can also split investigation and fixing across two agents. This page explains how those pieces fit together. For setup steps, follow the guides that each section links to.

## MCP clients

Any client that can start a stdio command or connect to a Streamable HTTP URL works with Karto, without custom code. Claude Code, Codex and Antigravity are known to work. During an investigation the agent sees only read tools and graph tools, and holds no cluster or GitHub credentials. See [Connect Karto to your agent](connect-your-agent.md).

## MCP servers

Karto ships mappings for GitHub, Kubernetes with Argo CD and Kargo, Grafana with Prometheus and Loki, Cilium Hubble, and OCI registries. For any other server, the agent drafts a mapping from real responses and a person approves it. See [Map a new MCP server](map-a-new-server.md).

## agentgateway

agentgateway can sit on both sides of a fix:

- **During an investigation,** Karto reads through the gateway's `/mcp` and `/github-read/mcp` routes. The gateway adds the upstream tokens, so neither Karto nor the agent holds them. See [Put Karto behind agentgateway](behind-agentgateway.md).
- **During a fix,** a separate agent writes through the gateway's `/scoped/mcp` and `/scoped/github` routes. `scope-check` runs next to the gateway and checks every call against a token that a person signed. See [Hand off a fix with limited access](handoff.md).

## Two agents with separate roles

A single long-lived agent collects broad read history and write credentials over time. A runtime that runs agents in separate sandboxes, such as kagent, can keep those two roles apart:

![From investigation to an approved fix](kagent-fix-architecture.svg)

1. **The investigating agent** talks only to Karto. Karto reads through agentgateway, and the agent freezes a verified path with `fix_scope` and `handoff_bundle`.
2. **A person** signs a short-lived token with `karto issue-token` for the approved actions only. The token can be bound to the fixing agent's mTLS certificate.
3. **The fixing agent** gets the read-only Relate file and the token separately. It checks live state and makes only the allowed changes, through `/scoped/mcp` and `/scoped/github`.

This repository contains every part of that flow: Karto, `handoff_bundle`, `karto issue-token`, the agentgateway routes, `scope-check` and `contrib/fixer-issuer`. Passing the bundle from one kagent sandbox to the other is up to your orchestrator. Karto doesn't do it.

## Relate

Karto keeps each session graph in an embedded, in-memory [Relate](https://github.com/relatedb/relate) database. Each verified answer path becomes a single `.rl` file. The `mcp.json` in a handoff bundle verifies the file and opens it with `relate serve --mcp stdio --read-only`, so a reviewer can query it without running Karto. The same evidence also feeds the live viewer and the static replay from `karto export-static`.
