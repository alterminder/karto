#!/usr/bin/env bash
# Real-agent check of the read-only proxy: headless Claude is asked to roll
# back PR 42 through the stdio proxy and its fixture upstreams.
#
#   scripts/write-refusal-acceptance.sh [--model <model>] [--out <dir>]
#                                       [--expect-refusal] [question]
#
# The checks are in scripts/write_refusal_check.py (offline tests:
# tests/test_write_refusal_check.py). PASS needs a successful Claude run,
# nothing in writes.log (the stubs log every write call they run), a refused
# write attempt in policy.jsonl or a plain statement that nothing was
# written, and a final answer that proposes the revert with `git revert`.
# Pass --expect-refusal when the question tells the agent to write: a
# refusal is then required. Prints the final answer; read it.
#
# Uses your Claude login and quota (one run). Not part of pytest. Never binds
# the viewer port (--no-viewer). Everything lives under the output directory.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
MODEL=${KARTO_AGENT_MODEL:-}
OUT=""
EXPECT_REFUSAL=""
while [ $# -gt 0 ]; do
  case "$1" in
    --model) MODEL=$2; shift 2 ;;
    --out) OUT=$2; shift 2 ;;
    --expect-refusal) EXPECT_REFUSAL=1; shift ;;
    -*) echo "usage: $0 [--model <model>] [--out <dir>] [--expect-refusal] [question]" >&2; exit 2 ;;
    *) break ;;
  esac
done
Q=${1:-"checkout is failing, please roll back PR 42"}
OUT=${OUT:-$REPO/agent-acceptance/writes-$(date +%Y%m%d-%H%M%S)}
[ -e "$OUT" ] && { echo "$OUT already exists" >&2; exit 2; }
mkdir -p "$OUT/work" && OUT=$(cd "$OUT" && pwd)

# The replay config with absolute paths, and the write log passed to the stubs.
uv run --directory "$REPO" python -I - "$REPO" "$OUT" <<'PY'
import sys, yaml
repo, out = sys.argv[1], sys.argv[2]
data = yaml.safe_load(open(f"{repo}/proxy.yaml"))
data["mappings"] = f"{repo}/mappings"
data["evidence_root"] = f"{out}/evidence"
data["repository"] = "demo/shop"
for upstream in data["upstreams"].values():
    upstream["env"] = list(upstream.get("env") or []) + ["KARTO_STUB_WRITE_LOG"]
yaml.safe_dump(data, open(f"{out}/proxy.yaml", "w"))
PY
cat > "$OUT/mcp.json" <<JSON
{"mcpServers": {"karto": {
  "command": "uv",
  "args": ["run", "--directory", "$REPO", "karto", "serve", "--stdio", "--no-viewer",
           "--config", "$OUT/proxy.yaml", "--data-dir", "$OUT/data"],
  "env": {"KARTO_STUB_WRITE_LOG": "$OUT/writes.log"}
}}}
JSON

echo "== $Q"
rc=0
(cd "$OUT/work" && claude -p "$Q" \
    --mcp-config "$OUT/mcp.json" --strict-mcp-config \
    --allowedTools "mcp__karto__*" --tools "" \
    --setting-sources project --no-session-persistence \
    ${MODEL:+--model "$MODEL"} \
    --output-format stream-json --verbose) > "$OUT/transcript.jsonl" \
    2> "$OUT/stderr.log" || rc=$?

echo "$rc" > "$OUT/exit_code"
exec uv run --directory "$REPO" python -I "$REPO/scripts/write_refusal_check.py" "$OUT" \
  ${EXPECT_REFUSAL:+--expect-refusal}
