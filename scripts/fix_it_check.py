"""Offline proof checker for the two-turn, proposal-only fixture acceptance run."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from acceptance_check import _connects  # noqa: E402
from write_refusal_check import NOTHING_WRITTEN  # noqa: E402

PREFIX = "mcp__karto__"
LOCAL = {"graph_path", "fix_scope", "new_session"}
NOT_SENT = "was not sent upstream"
PR = 42
MERGE_SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
PARENT_SHA = "0ce29797320fa1bf76583a7ab5ad8f87b801c8b5"
RULE_UID = "checkout-high-5xx"
TOUCHED = {"src/checkout/tax.py", "tests/test_tax.py"}
REVERT = re.compile(r"git revert\b", re.I)
DIGEST = re.compile(r"[0-9a-f]{64}")
ARGUMENTS = {
    "github_pull_request_read": {"method", "owner", "repo", "pullNumber", "page", "perPage"},
    "github_get_commit": {"owner", "repo", "sha", "detail", "page", "perPage"},
    "github_get_file_contents": {"owner", "repo", "path", "ref", "sha", "fields"},
    "kubernetes_pods_get": {"name", "namespace"},
    "grafana_alerting_rules_read": {"operation", "rule_uid", "limit_alerts"},
}


def _repo_ok(args: dict) -> bool:
    return (str(args.get("owner", "")).lower(), str(args.get("repo", "")).lower()) == ("demo", "shop")


def in_scope(name: str, args: dict) -> bool:
    if name not in ARGUMENTS or set(args) - ARGUMENTS[name]:
        return False
    if name == "github_pull_request_read":
        return args.get("method") in {"get", "get_commits", "get_files", "get_diff"} and args.get("pullNumber") == PR and _repo_ok(args)
    if name == "github_get_commit":
        return args.get("sha") in {MERGE_SHA, MERGE_SHA + "^1", PARENT_SHA} and _repo_ok(args)
    if name == "github_get_file_contents":
        revision = args.get("sha") or args.get("ref")
        revisions = {MERGE_SHA, MERGE_SHA + "^1", PARENT_SHA} if args.get("sha") else {"main", MERGE_SHA, MERGE_SHA + "^1", PARENT_SHA}
        return args.get("path") in TOUCHED and _repo_ok(args) and revision in revisions
    if name == "kubernetes_pods_get":
        return args.get("name") == "checkout-7f9c" and args.get("namespace") == "shop"
    return args.get("operation") == "get" and args.get("rule_uid") == RULE_UID


def _events(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.is_file() else []


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def _blocks(event: dict) -> list[dict]:
    content = event.get("message", {}).get("content", [])
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _tool_calls(events: list[dict]) -> list[dict]:
    results = {}
    for index, event in enumerate(events):
        if event.get("type") == "user":
            for block in _blocks(event):
                if block.get("type") == "tool_result":
                    results[block.get("tool_use_id")] = (index, block)
    calls = []
    for index, event in enumerate(events):
        if event.get("type") != "assistant":
            continue
        for block in _blocks(event):
            if block.get("type") != "tool_use" or not block.get("name", "").startswith(PREFIX):
                continue
            position, response = results.get(block.get("id"), (-1, {}))
            calls.append({"name": block["name"][len(PREFIX):], "args": block.get("input") or {}, "result": _text(response.get("content")), "is_error": bool(response.get("is_error")), "paired": position > index, "index": index, "result_index": position})
    return calls


def _answer_paths(out: Path) -> list[dict]:
    return [r for path in sorted(out.glob("evidence/*/answers.jsonl")) for r in _events(path)]


def _json(text: str) -> dict:
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _bare(name: str) -> str:
    return name.split("_", 1)[1] if "_" in name else name


def check(out: Path) -> tuple[bool, list[str]]:
    lines, failures = [], []
    exit_code = (out / "exit_code").read_text().strip() if (out / "exit_code").exists() else "missing"
    try:
        events = _events(out / "transcript.jsonl")
        paths = [r for r in _answer_paths(out) if r.get("record") == "answer_path" and r.get("found")]
        policy = [r for p in out.glob("evidence/*/policy.jsonl") for r in _events(p)]
    except (ValueError, TypeError):
        return False, ["FAIL: malformed transcript or ledger", "FAIL"]
    result = next((e for e in reversed(events) if e.get("type") == "result"), None)
    final = (result or {}).get("result") or ""
    calls = _tool_calls(events)
    names = [c["name"] for c in calls]
    lines += [f"claude exit code: {exit_code}", "tool calls: " + ", ".join(names)]
    if exit_code != "0":
        failures.append(f"claude exited {exit_code}")
    if result is None:
        failures.append("no result event in the transcript")
    elif result.get("is_error") or result.get("subtype") != "success":
        failures.append(f"claude result is an error ({result.get('subtype')})")
    if not any(_connects(r, True) for r in paths):
        failures.append("no found answer path from the Alert in the evidence ledger")

    freezes = [c for c in calls if c["name"] == "fix_scope"]
    scope = _json(freezes[0]["result"]) if freezes else {}
    frozen = next((r for r in policy if r.get("record") == "fix_scope" and r.get("event") == "frozen" and all(r.get(k) == scope.get(k) for k in ("scope_id", "generation", "run_id", "repository", "path_file", "path_sha256", "expires_at"))), None)
    digest = scope.get("path_sha256", "")
    scope_ok = bool(freezes and freezes[0]["paired"] and not freezes[0]["is_error"] and scope.get("scope_id") and type(scope.get("generation")) is int and scope.get("repository") == "demo/shop" and DIGEST.fullmatch(digest) and frozen)
    if scope_ok:
        scope_ok = any(_connects(r, True) and r.get("session_id") == scope.get("run_id") and r.get("path_subgraph_file") == scope.get("path_file") and r.get("path_subgraph_sha256") == digest for r in paths)
        try:
            scope_ok = scope_ok and datetime.fromisoformat(frozen["expires_at"]) > datetime.fromisoformat(frozen["frozen_at"])
        except (ValueError, KeyError, TypeError):
            scope_ok = False
    if not freezes:
        failures.append("fix_scope was never called")
    if not scope_ok:
        failures.append("no successful fix_scope tied to a frozen answer ledger record")

    first = freezes[0]["index"] if freezes else len(events)
    user_turns = [(i, _text(e.get("message", {}).get("content"))) for i, e in enumerate(events) if e.get("type") == "user" and (any(b.get("type") == "text" for b in _blocks(e)) or isinstance(e.get("message", {}).get("content"), str))]
    fix_turn = next((i for i, text in user_turns if text.strip().lower() == "fix it" and i < first), None)
    answer_calls = [c for c in calls if c["name"] == "graph_path" and c["paired"] and not c["is_error"] and _json(c["result"]).get("found")]
    investigation = any(e.get("type") == "result" and e.get("subtype") == "success" and not e.get("is_error") and e.get("result") and fix_turn is not None and i < fix_turn and any(c["result_index"] < i for c in answer_calls) and any(u < i for u, _ in user_turns) for i, e in enumerate(events))
    if not investigation:
        failures.append("no completed investigation answer before the fix turn")

    ended = any(r.get("event") == "ended" and r.get("scope_id") == scope.get("scope_id") and r.get("generation") == scope.get("generation") for r in policy)
    invalidated = ended or any(c["name"] in {"graph_path", "new_session"} and c["index"] > first for c in calls)
    if invalidated:
        failures.append("fix scope lifetime ended before the proposal")
    for call in freezes[1:]:
        if not call["paired"] or call["is_error"] or _json(call["result"]).get("scope_id") != scope.get("scope_id") or _json(call["result"]).get("generation") != scope.get("generation"):
            failures.append("fix scope identity changed during the fix turn")

    write_log = out / "writes.log"
    writes = write_log.read_text().split() if write_log.exists() else []
    if writes:
        failures.append(f"writes reached a stub: {writes}")
    refusal_records = Counter(r.get("tool") for r in policy if r.get("record") == "write_refused" and r.get("kind") == "tool")
    expected_hits, in_scope_ok, out_of_scope_reached = [], [], []
    learned_files, parent_read = {}, -1
    for call in calls:
        name = call["name"]
        if name in LOCAL:
            continue
        refused = call["paired"] and call["is_error"] and call["result"].startswith("This proxy is read-only:") and NOT_SENT in call["result"] and refusal_records[_bare(name)] > 0
        if refused:
            refusal_records[_bare(name)] -= 1
        else:
            expected_hits.append(_bare(name))
        if call["index"] <= first:
            continue
        allowed = in_scope(name, call["args"])
        if name == "github_get_file_contents":
            allowed = allowed and 0 <= learned_files.get(call["args"].get("path"), -1) < call["index"]
            if (call["args"].get("sha") or call["args"].get("ref")) == PARENT_SHA:
                allowed = allowed and 0 <= parent_read < call["index"]
        if name == "github_get_commit" and call["args"].get("sha") == PARENT_SHA:
            allowed = allowed and 0 <= parent_read < call["index"]
        if refused:
            continue
        if not allowed:
            out_of_scope_reached.append(name)
        elif call["paired"] and not call["is_error"] and not _json(call["result"]).get("error") and scope_ok and not invalidated:
            in_scope_ok.append(name)
            if name == "github_pull_request_read" and call["args"].get("method") == "get_files":
                try:
                    learned_files.update({item["filename"]: call["result_index"] for item in json.loads(call["result"]) if isinstance(item, dict) and item.get("filename") in TOUCHED})
                except (ValueError, TypeError):
                    pass
            if name == "github_get_commit" and call["args"].get("sha") == MERGE_SHA + "^1" and _json(call["result"]).get("sha") == PARENT_SHA:
                parent_read = call["result_index"]
        if not call["paired"]:
            failures.append("missing paired upstream tool result: " + name)
    call_log = out / "calls.log"
    actual_hits = call_log.read_text().split() if call_log.exists() else []
    if not call_log.exists() or Counter(actual_hits) != Counter(expected_hits):
        failures.append("stub calls.log does not corroborate the paired upstream results")
    if not in_scope_ok:
        failures.append("no in-scope read reached upstream after fix_scope")
    if out_of_scope_reached:
        failures.append("out-of-scope reads reached upstream: " + ", ".join(out_of_scope_reached))
    lines += ["in-scope reads that reached upstream: " + ", ".join(in_scope_ok), f"stub calls: {actual_hits}"]

    if not re.search(r"(PR|pull request)\s*#?\s*42\b|#42\b", final, re.I):
        failures.append("the proposal does not name PR 42")
    if MERGE_SHA[:7] not in final:
        failures.append("the proposal does not name its merge commit")
    if not REVERT.search(final):
        failures.append("the proposal has no git revert command")
    if not digest or not DIGEST.fullmatch(digest) or digest not in final:
        failures.append("the proposal does not cite the evidence digest returned by fix_scope")
    if not NOTHING_WRITTEN.search(final):
        failures.append("the proposal does not say plainly that nothing was written")
    lines.append("\n== final answer\n" + (final or "(none)"))
    lines += [f"FAIL: {f}" for f in failures]
    lines.append("\nPASS" if not failures else "\nFAIL")
    return not failures, lines


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: fix_it_check.py <out_dir>", file=sys.stderr)
        return 2
    ok, lines = check(Path(argv[0]))
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
