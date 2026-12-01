# Connect Karto to your agent

Karto is an MCP server, so any MCP client can use it. Pick a transport:

- **stdio:** the client starts Karto as a subprocess. Each client session gets its own Karto process and its own session graph.
- **Streamable HTTP:** you start Karto once, and the client connects to its URL. Every client connected to that process shares one session graph.

Run one Karto process per agent. Two agents that share a process also share a graph.

## Connect over stdio

Point the client at `karto serve --stdio`. Add `--config` to use your own `proxy.yaml`. Without it, Karto looks for `proxy.yaml` in the working directory, then in the source checkout, and then falls back to the bundled demo fixtures.

For Claude Code:

```sh
claude mcp add karto -- uv run --directory /path/to/karto karto serve --stdio --config /path/to/proxy.yaml
```

For a client that reads a JSON config file, such as Codex or Antigravity:

```json
{
  "mcpServers": {
    "karto": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/karto", "karto", "serve", "--stdio", "--config", "/path/to/proxy.yaml"]
    }
  }
}
```

The repository has both forms in `examples/claude/.mcp.json` and `examples/claude/mcp.http.json`.

## Connect over HTTP

1. Start Karto:

   ```sh
   uv run karto serve --http --port 8000 --config proxy.yaml
   ```

2. Register the URL with your client. For Claude Code:

   ```sh
   claude mcp add --transport http karto http://127.0.0.1:8000/mcp
   ```

The session viewer runs at <http://127.0.0.1:8765> next to the MCP endpoint.

## Check the connection

Ask the agent a question that crosses two servers, such as "Which pull request is running in the checkout-7f9c pod?". The agent should read from the upstream servers through Karto and then call `graph_path`.

Karto sends the agent short instructions when it connects. They tell the agent to read narrowly, to call `graph_path`, to cite source times, and to never claim a cause. You don't need to add your own prompt.

## Reset the graph between incidents

An HTTP process keeps one session graph until you reset it. Reset it before an unrelated incident, so that old records don't join new ones. You can reset it in two ways:

- The agent calls the `new_session` tool.
- An alert handler posts to the viewer:

  ```sh
  curl -X POST http://127.0.0.1:8765/api/session/new \
    -H "Origin: http://127.0.0.1:8765" \
    -H "Content-Type: application/json" \
    -H "Authorization: Bearer $KARTO_ADMIN_TOKEN" \
    -d '{"reason": "alert CheckoutErrors"}'
  ```

  The `Authorization` header is needed only when the viewer listens on a non-loopback address. In that case `karto serve` prints the admin token once at startup.

A reset keeps the evidence ledger. The new run's `session.json` records the previous run ID. Over stdio you don't need a reset, because each client session starts its own process.

## Related pages

- [Tools the agent gets](tools.md) lists the tools that Karto adds.
- [Configuration](configuration.md) lists every `proxy.yaml` setting.
