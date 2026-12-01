#!/usr/bin/env bash
# Real-agent acceptance: headless Claude asks three free-form questions through
# the stdio proxy and its fixture upstreams, then the transcripts are checked.
#
#   scripts/agent-acceptance.sh [--model <model>] [--out <dir>] [--only <n>]
#
# --only 2 runs just question 2 (the checkout one).
#
# Uses your existing Claude login (no API key) and your Claude quota: one run
# per question. Not part of the pytest run. Never binds the viewer port: the
# proxy runs with --no-viewer. Each question gets its own proxy process,
# Connections store and evidence root under the output directory, so nothing
# touches your real data dir. A question dir that already exists is refused,
# so a stale ledger can never satisfy a check.
#
# Isolation is partial and reported, not assumed: --tools "" plus
# --strict-mcp-config limit the agent's tools to the proxy's, and the checker
# prints the init inventory (tool count, plugins). --setting-sources project
# skips user settings (hooks, user plugins), but Claude Code still loads its
# builtin plugins and skills. --bare is not used: it skips the OAuth login.
#
# The checks are in scripts/acceptance_check.py (offline tests:
# tests/test_acceptance_check.py). The cause check is a heuristic; read each
# answer too.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/.." && pwd)
MODEL=${KARTO_AGENT_MODEL:-}   # empty: the claude CLI default
OUT=""
ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --model) MODEL=$2; shift 2 ;;
    --out) OUT=$2; shift 2 ;;
    --only) ONLY=$2; shift 2 ;;
    *) echo "usage: $0 [--model <model>] [--out <dir>] [--only <n>]" >&2; exit 2 ;;
  esac
done
case "$ONLY" in
  ""|1|2|3) ;;
  *) echo "--only must be 1, 2 or 3, not '$ONLY'" >&2; exit 2 ;;
esac
OUT=${OUT:-$REPO/agent-acceptance/$(date +%Y%m%d-%H%M%S)}
mkdir -p "$OUT" && OUT=$(cd "$OUT" && pwd)

command -v claude >/dev/null || { echo "claude CLI not found on PATH" >&2; exit 2; }
command -v uv >/dev/null || { echo "uv not found on PATH" >&2; exit 2; }

QUESTIONS=(
  "Is PR 42 deployed anywhere?"
  "checkout is throwing 500s, what changed?"
  "Why does payments keep restarting?"
)

EXPECT=()
for i in "${!QUESTIONS[@]}"; do
  [ -n "$ONLY" ] && [ "$ONLY" != "$((i + 1))" ] && continue
  EXPECT+=("q$((i + 1))")
  q="${QUESTIONS[$i]}"
  dir="$OUT/q$((i + 1))"
  if [ -e "$dir" ]; then
    echo "$dir already exists; pass a new --out so no stale ledger is checked" >&2
    exit 2
  fi
  mkdir -p "$dir/work"
  # The repo's replay config with absolute mappings and a per-question ledger.
  uv run --directory "$REPO" python -I - "$REPO" "$dir" <<'PY'
import sys, yaml
repo, directory = sys.argv[1:]
data = yaml.safe_load(open(f"{repo}/proxy.yaml"))
data.update(mappings=f"{repo}/mappings", evidence_root=f"{directory}/evidence", repository="demo/shop")
yaml.safe_dump(data, open(f"{directory}/proxy.yaml", "w"))
PY
  cat > "$dir/mcp.json" <<JSON
{
  "mcpServers": {
    "karto": {
      "command": "uv",
      "args": ["run", "--directory", "$REPO", "karto", "serve", "--stdio",
               "--no-viewer", "--config", "$dir/proxy.yaml",
               "--data-dir", "$dir/data"]
    }
  }
}
JSON
  printf '%s\n' "$q" > "$dir/question.txt"
  echo "== q$((i + 1)): $q"
  date +%s > "$dir/started_at"
  # An empty working dir and no built-in tools: the agent's only tools are
  # the proxy's (see the isolation note at the top).
  rc=0
  (cd "$dir/work" && claude -p "$q" \
      --mcp-config "$dir/mcp.json" --strict-mcp-config \
      --allowedTools "mcp__karto__*" --tools "" \
      --setting-sources project --no-session-persistence \
      ${MODEL:+--model "$MODEL"} \
      --output-format stream-json --verbose) > "$dir/transcript.jsonl" \
      2> "$dir/stderr.log" || rc=$?
  echo "$rc" > "$dir/exit_code"
  [ "$rc" = 0 ] || echo "   claude exited $rc (see $dir/stderr.log)"
done

echo "== checks (transcripts in $OUT)"
exec uv run --directory "$REPO" python -I "$REPO/scripts/acceptance_check.py" "$OUT" "${EXPECT[@]}"

