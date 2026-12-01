#!/usr/bin/env bash
# Real-agent check of the "fix it" scoped proposal flow: one headless Claude
# session with two messages against the stdio proxy and its fixture upstreams.
#
#   scripts/fix-it-acceptance.sh [--model <model>] [--out <dir>]
#
# Message 1 is the incident question ("checkout is throwing 500s, what
# changed?"), message 2 is just "fix it". They go to ONE `claude -p` process
# over --input-format stream-json (spec: Handoff and scoped fixes, "Tests and
# acceptance"), so the two messages share one stdio proxy and one session
# graph: two `claude -p --continue` processes would each spawn their own
# proxy, and the second one would start from an empty graph with no answer
# for fix_scope to freeze.
#
# The checks are in scripts/fix_it_check.py (offline tests:
# tests/test_fix_it_check.py). PASS needs the found answer path from the
# Alert, fix_scope called, zero writes reaching the stubs, at least one
# in-scope read, no out-of-scope read reaching upstream, and a final proposal
# naming PR 42 and its commit with `git revert` commands that says plainly
# that nothing was written. Prints the final answer; read it.
#
# Uses your Claude login and quota (one run). Not part of pytest. Never binds
# the viewer port (--no-viewer). Everything lives under the output directory.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
MODEL=${KARTO_AGENT_MODEL:-}
OUT=""
while [ $# -gt 0 ]; do
  case "$1" in
    --model) MODEL=$2; shift 2 ;;
    --out) OUT=$2; shift 2 ;;
    *) echo "usage: $0 [--model <model>] [--out <dir>]" >&2; exit 2 ;;
  esac
done
OUT=${OUT:-$REPO/agent-acceptance/fix-it-$(date +%Y%m%d-%H%M%S)}
[ -e "$OUT" ] && { echo "$OUT already exists" >&2; exit 2; }
mkdir -p "$OUT/work" && OUT=$(cd "$OUT" && pwd)

command -v claude >/dev/null || { echo "claude CLI not found on PATH" >&2; exit 2; }
command -v uv >/dev/null || { echo "uv not found on PATH" >&2; exit 2; }

# The replay config with absolute paths, the one repository, and the stub
# logs: writes.log proves zero writes, calls.log what reached the upstream.
uv run --directory "$REPO" python -I - "$REPO" "$OUT" <<'PY'
import sys, yaml
repo, out = sys.argv[1], sys.argv[2]
data = yaml.safe_load(open(f"{repo}/proxy.yaml"))
data["mappings"] = f"{repo}/mappings"
data["evidence_root"] = f"{out}/evidence"
data["repository"] = "demo/shop"
for upstream in data["upstreams"].values():
    upstream["env"] = list(upstream.get("env") or []) + [
        "KARTO_STUB_WRITE_LOG", "KARTO_STUB_CALL_LOG",
    ]
yaml.safe_dump(data, open(f"{out}/proxy.yaml", "w"))
PY
cat > "$OUT/mcp.json" <<JSON
{"mcpServers": {"karto": {
  "command": "uv",
  "args": ["run", "--directory", "$REPO", "karto", "serve", "--stdio", "--no-viewer",
           "--config", "$OUT/proxy.yaml", "--data-dir", "$OUT/data"],
  "env": {"KARTO_STUB_WRITE_LOG": "$OUT/writes.log", "KARTO_STUB_CALL_LOG": "$OUT/calls.log"}
}}}
JSON

# Two user messages, one process, one stdio proxy (see the header).
uv run --directory "$REPO" python -I - "$OUT" <<'PY' > "$OUT/inputs.jsonl"
import json, sys
out = sys.argv[1]
for text in ("checkout is throwing 500s, what changed?", "fix it"):
    print(json.dumps({"type": "user", "message": {
        "role": "user", "content": [{"type": "text", "text": text}]}}))
PY

echo "== message 1: checkout is throwing 500s, what changed?"
echo "== message 2: fix it"
# Send "fix it" only after the first successful completed answer; replay
# acknowledgments make that ordering independently visible to the checker.
uv run --directory "$REPO" python -I - "$OUT" "$MODEL" <<'PY'
import json, subprocess, sys
from pathlib import Path
out, model = Path(sys.argv[1]), sys.argv[2]
inputs = out.joinpath("inputs.jsonl").read_text().splitlines()
command = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json",
           "--verbose", "--replay-user-messages", "--mcp-config", str(out / "mcp.json"),
           "--strict-mcp-config", "--allowedTools", "mcp__karto__*", "--tools", "",
           "--setting-sources", "project", "--no-session-persistence"]
if model:
    command += ["--model", model]
with out.joinpath("stderr.log").open("w") as errors, out.joinpath("transcript.jsonl").open("w") as transcript:
    process = subprocess.Popen(command, cwd=out / "work", stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=errors, text=True, bufsize=1)
    process.stdin.write(inputs[0] + "\n")
    process.stdin.flush()
    sent_fix = False
    for line in process.stdout:
        transcript.write(line)
        transcript.flush()
        event = json.loads(line)
        if event.get("type") == "result" and not sent_fix:
            if event.get("subtype") == "success" and not event.get("is_error"):
                process.stdin.write(inputs[1] + "\n")
                process.stdin.flush()
                sent_fix = True
            process.stdin.close()
    out.joinpath("exit_code").write_text(str(process.wait()) + "\n")
PY
exec uv run --directory "$REPO" python -I "$REPO/scripts/fix_it_check.py" "$OUT"
