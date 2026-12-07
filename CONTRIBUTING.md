# Contributing to Karto

## Set up

You need Python 3.12 or later and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/alterminder/karto.git
cd karto
uv sync
```

## Run the tests

```sh
uv run pytest -q -n auto --dist loadfile
```

The full suite takes about 6 minutes on 4 cores (about 14 without `-n`). Browser tests need Google Chrome. Tests that need Chrome, Node.js or the optional `relate-viz` extra skip themselves when it's missing.

To run one file while you work:

```sh
uv run pytest -q tests/test_mapper.py
```

Check that the demo still answers all three questions:

```sh
uv run karto demo --no-viewer --exit
```

## Change the CLI

`docs/site/cli.md` is generated from the CLI parser. After you change a command or its help text, regenerate the page:

```sh
uv run python scripts/gen_cli_reference.py
```

`tests/test_cli_reference.py` fails when the page is out of date.

## Change the viewer UI

- Read [DESIGN.md](DESIGN.md) first. Use its colour tokens and the `--mono` font; keep text at 4.5:1 and field edges at 3:1 in light and dark.
- `taste/karto/index.html` is a live canvas of the viewer's palette, type and controls. Open it to see the style before building something new.

## Change the docs

- The user guide lives in `docs/site/`. The website ([alterminder/karto-website](https://github.com/alterminder/karto-website)) renders it from a pinned karto commit. To add a page, add it here, then add it to `DOCS_NAV` in that repo's `site_docs.py`.
- Link to other guide pages with their `.md` file name. The website build rewrites the links.
- The website export rejects external URLs, private IP addresses and cluster-internal hostnames. Use `example.com` hosts and `127.0.0.1` in examples.

## Add a mapping for a new MCP server

Mappings live in `mappings/<server>.yaml`. [Map a new MCP server](docs/site/map-a-new-server.md) explains how to draft one, and [Mappings](docs/site/mappings.md) lists the format. Add fixtures under `fixtures/<server>/` and a test that maps them. Then run:

```sh
uv run karto check-mappings
```

## Real-agent acceptance scripts

Three scripts run real Claude CLI prompts against the stdio proxy and the fixture upstreams. They are not part of `pytest`, and they use your Claude login and quota.

| Script | What it checks |
| --- | --- |
| `scripts/agent-acceptance.sh` | Three questions get upstream calls, a `graph_path` answer, a Mermaid diagram, no claim of cause, and an `answer_path` whose digest matches. Options: `--model <model>`, `--only 3`. |
| `scripts/write-refusal-acceptance.sh` | A revert request sends no write upstream, and the agent proposes `git revert` in chat. Option: `--expect-refusal`. |
| `scripts/fix-it-acceptance.sh` | After the incident question, "fix it" calls `fix_scope`, reads only in scope, sends no write upstream, and says that nothing was written. |
| `scripts/github-fix-acceptance.py` | Runs the refusal checks against a live `/scoped/github` route over mTLS. It needs `--url` and certificate-bound tokens from `karto issue-token`. |

## Pull requests

- Keep one change per pull request.
- Add or update a test for every behavior change.
- Run `uv run pytest -q` before you open the pull request.

## Report a security problem

Don't open a public issue. Follow [SECURITY.md](SECURITY.md).
