# Quickstart

**How do I run Karto and connect it to my agent?**

Start by watching a replay in your browser, then run the local demo (`karto demo`), then add Karto as an MCP server to Claude Code or another MCP client.

## 1. Watch a replay

Open the [scenario gallery](https://karto.im/scenarios.html) or [scenario 01 in the player](https://karto.im/replay.html) to see how Karto links alerts, pods, images, commits and pull requests without installing anything.

## 2. Run the local demo

With `uv` installed, run the read-only scripted demo with no cluster and no API key:

```sh
uvx --from git+https://github.com/alterminder/karto karto demo
```

Or from a local checkout:

```sh
uv run karto demo
```

The demo runs three questions against bundled Kubernetes, GitHub and Grafana fixture stubs, serves the live session viewer on port 8765, and saves verified `.rl` path files under `./evidence/<run_id>/`.

If you prefer Docker:

```sh
docker build -t karto:dev . && docker run --rm -p 8765:8765 -v karto-evidence:/app/evidence karto:dev
```

### Full investigate-to-fix loop (`--fixer`)

Runs the investigation, `fix_scope`, `handoff_bundle`, a signed `issue-token` and `agentgateway` + `scope-check` enforcement against a local stub writer. No cluster needed:

```sh
uv run karto demo --fixer
# Or in Docker (runs non-root, no runtime download):
docker build -t karto:dev . && docker run --rm -p 127.0.0.1:8765:8765 karto:dev demo --fixer
```

On `uv`/`uvx`, `--fixer` downloads and SHA-256-verifies `agentgateway` v1.7.0 into `~/.cache/mcgp/agentgateway/v1.7.0/`. Set `AGENTGATEWAY_BINARY=/path/to/agentgateway` to use your own binary.

### Open the static replay

Export a self-contained HTML replay that works offline from `file://` or GitHub Pages:

```sh
uv run karto export-static --out dist/static-replay
python3 -m http.server -d dist/static-replay 8766
```

With the optional `relate-viz` extra (`uv sync --extra relate-viz`, GPL-3.0) the export also includes Relate graph viewer pages.

## 3. Add Karto to your agent

Karto runs over **stdio** (launched by the client) or **Streamable HTTP** (already running with `karto serve --http`).

### Claude Code over stdio

From a checkout (`examples/claude/.mcp.json`):

```sh
claude mcp add karto -- uv run --directory /path/to/karto karto serve --stdio
```

Or without cloning the repo:

```sh
claude mcp add karto -- uvx --from git+https://github.com/alterminder/karto karto serve --stdio
```

### Claude Code over HTTP

Start the proxy server first, then register the HTTP endpoint (`examples/claude/mcp.http.json`):

```sh
uv run karto serve --http --port 8000
claude mcp add --transport http karto http://127.0.0.1:8000/mcp
```

At initialize, Karto sends the MCP client short operating instructions so no prompt engineering is required. Ask your agent to investigate an alert or check whether a pull request is live.

## 4. Connect your own servers

Use the interactive [Try it path picker](https://karto.im/try.html) to generate step-by-step commands for Docker, `uv`, your Kubernetes cluster, Grafana, GitHub, or an `agentgateway` sidecar. To map tools from a custom MCP server, read [Mappings](mappings.md).

## Limits and what it costs

- One Karto process holds one active session graph in memory. In HTTP mode, clients share that session until `new_session` resets it, which is why there is no public shared MCP endpoint.
- The demo uses bundled fixture stubs and needs no upstream tokens. Against real servers, reads pass through unchanged and writes are always refused.
- Agents using Karto typically take more tokens than direct MCP calls on small tasks, while trading tokens for verified links and fewer made-up edges on larger graphs. See [Evaluation results](evaluation.md).
