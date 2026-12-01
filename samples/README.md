# Sample session export

This is an older, unchanged export. Its schema and short keys describe that
artifact, not a newly generated session. Current exports use schema version 2,
repository-qualified Commit/PR keys and registry-qualified ImageTag keys.

`incident_path.rl` is the closed, verified path subgraph for the replay
incident: **Alert -> Pod -> ImageTag -> Commit -> PullRequest** (question 2,
"Why is checkout failing?"). It is a single-file [Relate](https://relatedb.ai)
store, schema version 1 (`LedgerMeta.schema_version`), holding 10 nodes and
9 relationships: the five path records, their `ToolCall` provenance and the
`OBSERVED` edges that tie each record to the call that fetched it. The path
records carry their own domain properties; the join edges carry `call_ids`;
and the full call provenance (`called_at`, `mapping_rev`, server and tool)
lives on the `ToolCall` nodes.

`answers.jsonl` is the `answer_path` record the proxy wrote for this path,
copied unchanged from the same run. It still names the file `path_0002.rl`,
and its `path_subgraph_sha256` is the digest a fixing agent checks.

The digest in `SHA256SUMS` pins this exact export. Session UUIDs and call
timestamps differ on every run, so a regenerated file has a different
digest; update `SHA256SUMS` whenever you replace the sample.

## Regenerate

From the repository root, with the dev environment installed (`uv sync`):

```sh
uv run karto demo --no-viewer --exit
cp evidence/<run_uuid>/path_0004.rl samples/incident_path.rl
grep '"path_0004.rl"' evidence/<run_uuid>/answers.jsonl > samples/answers.jsonl
shasum -a 256 samples/incident_path.rl   # put the new digest in SHA256SUMS
```

In the current demo, `path_0001.rl` and `path_0002.rl` are partial paths;
`path_0003.rl` is question 1's release path, `path_0004.rl` is question 2's
incident path, and `path_0005.rl` is question 3's payments path. All five
`graph_path` calls write an answer record and a path export. The ledger closes
each store before hashing it. Regeneration replaces this historical sample:
update its recorded filename, digest and example output together.

## Open it (read-only)

relate-db ships no CLI; open the store from Python. `read_only=True` loads
the file once and refuses writes, so the sample can never be modified by
accident:

```python
import relate

db = relate.connect("samples/incident_path.rl", read_only=True)
try:
    rows = db.execute(
        "MATCH p = shortestPath((a:Alert)-[*]-(b:PullRequest)) "
        "RETURN [n IN nodes(p) | labels(n)[0] + ' ' + n.key] AS path"
    ).fetchall()
    for row in rows:
        print(" -> ".join(row["path"]))
finally:
    db.close()
```

Prints:

```
Alert CheckoutHigh5xx/shop/checkout-7f9c -> Pod shop/checkout-7f9c -> ImageTag 1c1c15b53360a54ddf089e56e7153f1ad769fa10 -> Commit 1c1c15b53360a54ddf089e56e7153f1ad769fa10 -> PullRequest 42
```

`uv run pytest tests/test_samples.py` checks the digest and re-opens the
store read-only.

## Hand it to a fixing agent

Read-only evidence handoff is built. Proposal-only v1 ends in chat with an
explicit nothing-written statement; opening this sample authorizes no action.
The [canonical handoff](../README.md#hand-off-to-a-fixing-agent) explains the
trusted-ledger assumption: someone who can rewrite both files can forge their
pair, so digest verification is not an authorization boundary. On the sample,
check the file against its answer_path record. This exits non-zero on a
mismatch or missing file:

```sh
uv run karto verify-evidence samples/answers.jsonl samples/incident_path.rl
# OK       samples/incident_path.rl  sha256=f2be0823...
```

Then open it read-only through Relate's own MCP server. The server is the
separate signed `relate` CLI, installed on the reader's host, not in the Docker
image (`curl -sSfL https://relatedb.ai/install.sh | bash`). For generated
host-path configuration after export, see [handoff-config](../README.md#hand-off-to-a-fixing-agent).
It lists only `get_schema` and `read_cypher`. Replace `/abs/repo` in the last
two arguments with the absolute path to your checkout. They reach `sh` as
`$1` and `$2`, so a path with spaces or quotes is safe. The gate copies the
file to a private temp directory, verifies the copy, and serves that copy:

```json
{
  "mcpServers": {
    "incident-evidence": {
      "command": "sh",
      "args": ["-c", "d=$(mktemp -d) && trap 'rm -rf \"$d\"' EXIT && f=\"$d/${2##*/}\" && cp -- \"$2\" \"$f\" && karto verify-evidence \"$1\" \"$f\" >&2 && relate serve --database \"$f\" --mcp stdio --read-only", "sh", "/abs/repo/samples/answers.jsonl", "/abs/repo/samples/incident_path.rl"]
    }
  }
}
```

`read_cypher` with the query above returns the same path. A write or a
second statement is rejected, and the file's digest does not change.
`uv run pytest tests/test_handoff.py` runs this session with the FastMCP
client when `relate` is on `PATH`, and skips that part otherwise.
