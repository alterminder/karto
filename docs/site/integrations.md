# Integrations

**How does Karto connect to your AI agent, MCP gateway, upstream tools, and multi-agent runtimes?**

Karto speaks standard MCP over `stdio` or streamable HTTP. You can place it directly in front of upstream MCP servers, route traffic through `agentgateway`, hand frozen evidence to `Relate` in read-only mode, or embed the same boundary in a two-agent runtime such as `kagent`.

## 1. AI coding agents (MCP clients)

Any MCP client that can launch a local command or connect to a streamable HTTP endpoint works with Karto without custom SDK code:

- **Claude Code / Codex / Antigravity:** configure Karto as a `stdio` MCP server pointing at your `mcp-proxy` config file (or the self-contained `karto demo` bundle).
- **Separate fixer session:** after an investigation freezes its path, a second agent session mounts only the generated `handoff/<scope_id>/mcp.json` bundle so it sees the verified evidence graph before acting.

Because Karto registers only read-only and graph tools during investigation, the client holds no cluster or GitHub credentials.

## 2. Upstream MCP servers and custom mappings

During investigation, Karto aggregates multiple read-only MCP upstreams into one tool namespace:

- **Built-in incident stack:** Kubernetes (pods, ReplicaSets, Deployments, Events), Grafana / Alertmanager / Prometheus, Cilium Hubble, and GitHub read endpoints.
- **Any other MCP server:** start a session with `draft_mapping` to inspect sample upstream JSON responses and draft field extractors, then review and save the mapping file before running in live mode. See [Mappings](mappings.html) and [Where Karto fits](where-karto-fits.html).

## 3. `agentgateway` and scoped write enforcement

For live clusters, `agentgateway` sits behind Karto on investigation reads and in front of upstream write endpoints for approved fixes:

- **Investigation routes (`/mcp`, `/github-read/mcp`):** Karto forwards approved read-only tool calls through `agentgateway`, which injects upstream tokens so secrets stay outside the proxy and agent context.
- **Fix routes (`/scoped/mcp`, `/scoped/github`):** after a human approves `handoff/<scope_id>/brief.md` and mints a short-lived ES256 JWT with `karto issue-token`, the fixing agent connects to `agentgateway`'s mTLS listener.
- **`scope-check` `extAuthz` sidecar:** verifies the JWT signature, expiration (up to 15 minutes), optional X.509 client certificate binding (`cnf.x5t#S256` with a SPIFFE ID), and every `tools/call` argument before forwarding Kubernetes Pod restarts or single-PR GitHub fixes (minted via `contrib/fixer-issuer`).

See [Handing off with limited access](handoff.html) for the step-by-step handoff and token flow.

## 4. Multi-agent runtimes (`kagent` pattern)

Instead of letting one long-lived session accumulate broad read history and write credentials, multi-agent runtimes such as `kagent` can isolate the two roles across separate sandboxed actors that share the same MCP gateway:

![From investigation to an approved fix](kagent-fix-architecture.svg)

In this proposed deployment pattern:

1. **Investigator actor (`Session A`)** talks only through Karto, which reads Kubernetes, Grafana, Hubble, and GitHub through `agentgateway` and freezes a verified path with `fix_scope` and `handoff_bundle`.
2. **Human approval (`karto issue-token`)** signs only the approved Kubernetes or GitHub actions into a short-lived JWT bound to the fixer actor's mTLS certificate.
3. **Fixer actor (`Session B`)** receives the read-only Relate snapshot and the scoped grant separately, re-checks live state, and executes only permitted changes through `/scoped/mcp` and `/scoped/github`.

What runs today: the `karto` proxy, `handoff_bundle`, `karto issue-token`, `agentgateway` routes, `scope-check`, and `contrib/fixer-issuer` are implemented in this repository. Automatic cross-session dispatch inside `kagent` actors is the proposed deployment pattern illustrated above.

## 5. `Relate` graph store and offline viewers

- **In-session store:** Karto writes extracted entities and reviewed cross-server links into an embedded `:memory:` `Relate` graph per session.
- **Read-only evidence inspection:** `handoff/<scope_id>/mcp.json` runs `karto verify-evidence` into a temporary directory and launches `relate serve --mcp stdio --read-only` so a reviewer or fixer can inspect the frozen `.rl` snapshot without running the full stack.
- **Interactive and static viewers:** the same trace exports to the live timeline viewer (`karto export-static`) and the offline HTML replay. See [How it works](how-it-works.html) and [What is kept and what is deleted](what-is-kept.html).

## Limits and what it costs

- **No ambient cross-agent delivery:** Karto produces the verified `handoff_bundle`; delivering the bundle and scoped grant to a separate runtime actor is handled by your orchestrator or operator workflow.
- **Narrow write surface:** `scope-check` enables scoped Pod deletes (for approved Deployment restarts) and one-PR GitHub fixes; `Secret` resources, `main` pushes, and arbitrary cluster mutations remain blocked.
