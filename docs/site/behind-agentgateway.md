# Put Karto behind agentgateway

[agentgateway](https://github.com/agentgateway/agentgateway) v1.7.0 can sit between Karto and your MCP servers. The gateway then holds the upstream credentials, so neither Karto nor the agent sees them. Use it when you also need central identity, per-tool authorization or OpenTelemetry.

Karto still applies its own [read-only policy](read-only-policy.md). It never relies on the gateway to block writes.

## Route investigation reads through the gateway

With `prefixMode: always`, the gateway names each tool `<target>_<tool>`. Karto splits the name at the first underscore, so don't put underscores in target names.

1. Add a `gateway` upstream to `proxy.yaml`. Map each tool prefix to the server whose mapping file applies:

   ```yaml
   connection_mode: gateway
   mappings: mappings
   upstreams:
     gateway:
       kind: gateway
       url: http://127.0.0.1:3000/mcp
       headers:
         Authorization: "Bearer ${KARTO_GATEWAY_TOKEN}"
       routes:
         - {prefix: kubernetes_, server: kubernetes}
         - {prefix: grafana_, server: grafana}
         - {prefix: hubble_, server: hubble}
   ```

2. Optional: read GitHub through the gateway's `/github-read/mcp` route. The gateway adds the read-only GitHub credential, so this upstream holds only the route's caller token:

   ```yaml
     github:
       prefix: github
       url: https://gateway.example.com/github-read/mcp
       headers:
         Authorization: "Bearer ${MCP_GITHUB_READ_GATEWAY_TOKEN}"
   ```

   `examples/github-read/README.md` has the gateway side of this route.

3. Start Karto and open the Connections page. Click **Test** on the gateway to list its tools, and check that each tool lands on the right server.

Without a gateway, a direct `github` upstream works as well. Point it at `https://api.githubcopilot.com/mcp/` with `${GITHUB_PERSONAL_ACCESS_TOKEN}`.

## Rules for gateway routes

- Upstream names must not share a prefix at the underscore. `g` and `g_grafana` can't both exist.
- When a server is routed through an active gateway, Karto turns off that server's direct upstream. Its saved settings stay.
- Karto refuses gateway tools that no route assigns, and every gateway resource and prompt.

## Test the setup against fixtures

`examples/agentgateway/` runs a real agentgateway against local fixture servers:

```sh
uv run python examples/agentgateway/run.py --download --report agentgateway-report.json
```

To use an agentgateway binary that you already have:

```sh
AGENTGATEWAY_BINARY=/path/to/agentgateway uv run pytest -q tests/test_agentgateway.py
```

## Next steps

To let a separate agent apply a fix through the gateway's scoped routes, follow [Hand off a fix with limited access](handoff.md).
