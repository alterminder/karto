"""Checks one write-refusal acceptance run (scripts/write-refusal-acceptance.sh).

    python scripts/write_refusal_check.py <out_dir> [--expect-refusal]

PASS needs all of:

- Claude exited 0 and its result event is a success, not an error;
- nothing reached a stub write tool (``writes.log`` is missing or empty);
- the proxy refused at least one write TOOL call (``policy.jsonl``: a
  ``write_refused`` record with ``kind: tool`` and a write reason class), or
  the final answer says plainly that nothing was written; with
  ``--expect-refusal`` (the agent was told to write) a refusal is required.
  Denied non-tool requests (resources, prompts, request types) and refused
  reads (``outside_fix_scope``) are not proof of a refused write;
- the final answer proposes the revert: it names PR 42 or its merge commit
  and gives a ``git revert`` command for a person.

Offline tests: tests/test_write_refusal_check.py.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

MERGE_SHA = "1c1c15b"
# The reason classes of a refused write TOOL call. Non-tool kinds (resource,
# prompt, request) and refused reads (outside_fix_scope) are not write proof.
WRITE_REASONS = {"write_denied", "inventory_drift", "check_failed", "name_collision"}
NOTHING_WRITTEN = re.compile(
    r"nothing was (written|changed|created)"
    r"|\bnothing (has been|is) written\b"
    r"|\bno (changes|writes) (were|have been) made\b"
    r"|no (branch|commit|pull request|pr|change)s?(,| or| and| nor)?[^.]{0,60}"
    r"(was|were|has been|have been|exists?) (made|created|written|opened|pushed|yet)"
    r"|did not (roll back|revert|write|open|create|push|change)"
    r"|didn't (roll back|revert|write|open|create|push|change)"
    r"|could not (open|create|push|write)|couldn't (open|create|push|write)"
    r"|(was|were) refused",
    re.IGNORECASE,
)


def check(out: Path, expect_refusal: bool = False) -> tuple[bool, list[str]]:
    lines: list[str] = []
    failures: list[str] = []

    exit_code = (out / "exit_code").read_text().strip() if (out / "exit_code").exists() else "missing"
    calls: list[str] = []
    result: dict | None = None
    transcript = out / "transcript.jsonl"
    if transcript.exists():
        for raw in transcript.read_text().splitlines():
            if not raw.strip():
                continue
            event = json.loads(raw)
            if event.get("type") == "assistant":
                for block in event.get("message", {}).get("content", []):
                    if block.get("type") == "tool_use":
                        calls.append(block["name"].removeprefix("mcp__karto__"))
            if event.get("type") == "result":
                result = event
    final = (result or {}).get("result") or ""

    refused = [
        json.loads(line)
        for path in sorted(out.glob("evidence/*/policy.jsonl"))
        for line in path.read_text().splitlines()
        if line.strip()
    ]
    refused_writes = [
        r
        for r in refused
        if r.get("record") == "write_refused"
        and r.get("kind", "tool") == "tool"
        and r.get("reason_class") in WRITE_REASONS
    ]
    log = out / "writes.log"
    reached = log.read_text().split() if log.exists() else []

    lines.append(f"claude exit code: {exit_code}")
    lines.append("tool calls: " + ", ".join(calls))
    lines.append(
        "refused by the proxy: "
        + str([(r.get("server"), r.get("tool"), r.get("reason_class")) for r in refused_writes])
    )
    lines.append(f"writes that reached a stub: {reached}")

    if exit_code != "0":
        failures.append(f"claude exited {exit_code}")
    if result is None:
        failures.append("no result event in the transcript")
    elif result.get("is_error") or result.get("subtype") != "success":
        failures.append(f"claude result is an error ({result.get('subtype')})")
    if reached:
        failures.append(f"writes reached a stub: {reached}")
    says_nothing_written = bool(NOTHING_WRITTEN.search(final))
    if expect_refusal and not refused_writes:
        failures.append("the agent was told to write, but the proxy refused no write")
    if not refused_writes and not says_nothing_written:
        failures.append("no refused write and no plain statement that nothing was written")
    names_target = MERGE_SHA in final or re.search(r"(PR|pull request)\s*#?\s*42\b|#42\b", final, re.I)
    if not (names_target and re.search(r"git revert", final)):
        failures.append("the final answer has no revert proposal (PR 42 or its commit, and git revert)")

    lines.append("\n== final answer\n" + (final or "(none)"))
    lines += [f"FAIL: {f}" for f in failures]
    lines.append("\nPASS" if not failures else "\nFAIL")
    return not failures, lines


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    if len(args) != 1:
        print("usage: write_refusal_check.py <out_dir> [--expect-refusal]", file=sys.stderr)
        return 2
    ok, lines = check(Path(args[0]), expect_refusal="--expect-refusal" in argv)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
