# Quickstart

In this tutorial you run Karto's demo, watch it build a graph, and then connect Karto to Claude Code. You need [uv](https://docs.astral.sh/uv/). You don't need a cluster or an API key.

## 1. Run the demo

```sh
uvx --from git+https://github.com/alterminder/karto karto demo
```

The demo sends three scripted questions through the real proxy. Bundled fixtures stand in for GitHub, Kubernetes and Grafana MCP servers. When the third question is answered, the terminal prints this line:

```text
DEMO OK: all three questions answered from one session graph.
```

The demo keeps running so that you can look at the result. Press Ctrl+C when you're done.

## 2. Look at the graph

Open the viewer at <http://127.0.0.1:8765>.

The viewer shows the latest answer path:

```text
Alert -> Pod -> ImageTag -> Commit -> PullRequest
```

Each record shows the time from its source system. Hover over a link to see the tool call that produced it. Turn off **Answer only** to see every record that the three questions read.

The demo also saved each answer path in `./evidence/<run_id>/`. Every path file there has a SHA-256 digest in `answers.jsonl`.

## 3. Connect Karto to Claude Code

Add Karto as an MCP server. Claude Code then starts Karto over stdio with the same demo fixtures:

```sh
claude mcp add karto -- uvx --from git+https://github.com/alterminder/karto karto serve --stdio
```

From a local checkout, use this command instead:

```sh
claude mcp add karto -- uv run --directory /path/to/karto karto serve --stdio
```

To run Karto as a long-lived HTTP server, start it first and then register its URL:

```sh
uv run karto serve --http --port 8000
claude mcp add --transport http karto http://127.0.0.1:8000/mcp
```

Start Claude Code and ask: "Which change is behind the CheckoutHigh5xx alert?"

Claude reads from the fixture servers through Karto, calls `graph_path`, and answers with a Mermaid diagram of the path. Karto sends short instructions to the agent when it connects, so you don't need a special prompt.

## Next steps

- To point Karto at your own servers, follow [Run Karto against your cluster](run-on-your-cluster.md).
- To connect a client other than Claude Code, follow [Connect Karto to your agent](connect-your-agent.md).
- To learn what happens to each call, read [How it works](how-it-works.md).
- To pick the commands for your setup, open the [Try it path picker](https://karto.im/try.html).

## Other ways to run the demo

### Run the demo in Docker

```sh
docker build -t karto:dev .
docker run --rm -p 8765:8765 -v karto-evidence:/app/evidence karto:dev
```

The container runs as a non-root user and keeps the evidence ledger in the `karto-evidence` volume.

### Run the full investigate-to-fix loop

Add `--fixer` to run the investigation, `fix_scope`, `handoff_bundle`, a signed `issue-token` and the `scope-check` enforcement in front of a local stub writer:

```sh
uv run karto demo --fixer
```

In Docker, the image already contains agentgateway:

```sh
docker build -t karto:dev . && docker run --rm -p 127.0.0.1:8765:8765 karto:dev demo --fixer
```

With `uv`, the first `--fixer` run downloads agentgateway v1.7.0 and checks its SHA-256. To use your own binary, set `AGENTGATEWAY_BINARY=/path/to/agentgateway`.

### Open the static replay

Export a replay that works offline from `file://` or GitHub Pages:

```sh
uv run karto export-static --out dist/static-replay
python3 -m http.server -d dist/static-replay 8766
```

Then open <http://127.0.0.1:8766/replay.html>. If you install the optional `relate-viz` extra with `uv sync --extra relate-viz`, the export also includes Relate graph viewer pages. That extra is GPL-3.0.
