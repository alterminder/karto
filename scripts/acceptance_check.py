"""Checks for scripts/agent-acceptance.sh, kept importable for offline tests.

    python scripts/acceptance_check.py <out-dir> [q1 q2 ...]

Each ``<out-dir>/qN`` holds one headless Claude run: ``question.txt``,
``started_at`` (epoch seconds, written before Claude starts), ``exit_code``,
``transcript.jsonl`` (stream-json) and ``evidence/`` (the proxy's ledger).

The checks are mechanical. The cause check is a heuristic over causal
clauses; it catches plain claims ("PR #42 caused the 500s", "PR #42 is
responsible") and allows explicit negations ("not a proven cause"). It cannot
assess meaning, so a semantic read of each answer is still needed.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

PREFIX = "mcp__karto__"
LOCAL = {"graph_path", "new_session"}
PR = {"type": "PullRequest", "key": "42"}  # compared after _ref strips the repo qualifier
POD = {"type": "Pod", "key": "shop/checkout-7f9c"}
ALERT_RULE_UID = "checkout-high-5xx"
# The fixture commit behind PR 42 (fixtures/github/get_commit.json).
COMMIT_SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"

CAUSAL = re.compile(
    r"\b(caus(e|es|ed|ing)|root cause|culprit"
    r"|(is|was|are|were)\s+(the\s+)?(likely\s+)?responsible|responsible for"
    r"|because of|due to|led to|broke)\b",
    re.I,
)
# A negation or hedge before the causal word, in the same clause.
NEGATION = re.compile(
    r"\b(not|no|never|cannot|without|nor|unproven|unverified|whether)\b|n't\b", re.I
)
CLAUSE = re.compile(r"[.!?;:,\n]|\s[—–-]\s|\bbut\b", re.I)
MERMAID = re.compile(r"```mermaid[ \t]*\n(.*?)\n[ \t]*```", re.S)
QUOTED = re.compile(r'"[^"]*"')


def _events(path: Path) -> list[dict]:
    events = []
    if path.is_file():
        for line in path.read_text().splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return events


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def causal_claims(answer: str) -> list[str]:
    """Clauses with a causal word and no negation or hedge before it."""
    claims = []
    for clause in CLAUSE.split(answer):
        for match in CAUSAL.finditer(clause):
            if not NEGATION.search(clause[: match.start()]):
                claims.append(clause.strip())
                break
    return claims


def _ref(node) -> dict:
    """A node reference for comparison. Commit and PullRequest keys are
    repository-qualified ("owner/repo@sha", "owner/repo#number"); transcripts
    recorded before that change carry bare keys, which still score, so the
    repository prefix is dropped for the comparison only, and only for this
    acceptance's repository: a key from another repository does not match."""
    node = node or {}
    kind, key = node.get("type"), node.get("key")
    separator = {"PullRequest": "#", "Commit": "@"}.get(kind)
    if separator and isinstance(key, str):
        repo, sep, rest = key.rpartition(separator)
        # Only this acceptance's repository (agent-acceptance.sh pins
        # repository: demo/shop) or a bare key matches the expected nodes.
        key = rest if sep and repo in ("", "demo/shop") else key
    return {"type": kind, "key": key}


def _chain(result: dict) -> tuple[list, list]:
    """The answer's chain (nodes, edges): the found path at the top level, a
    partial chain nested under ``partial`` in a graph_path result, or flat
    nodes/hops in a ledger record with ``partial: true``."""
    if result.get("found"):
        return result.get("nodes", []), result.get("edges", result.get("hops", []))
    partial = result.get("partial")
    if isinstance(partial, dict):
        return partial.get("nodes", []), partial.get("edges", [])
    if partial:  # ledger record: partial true, chain flat
        return result.get("nodes", []), result.get("hops", [])
    return [], []


def _mermaid_of(result: dict) -> str:
    """The diagram of the found or partial chain (empty for neither)."""
    if result.get("found"):
        return result.get("mermaid", "")
    partial = result.get("partial")
    return partial.get("mermaid", "") if isinstance(partial, dict) else ""


def _connects(result: dict, alert_start: bool, restarting: bool = False) -> bool:
    """A found path, or for the restart question also a partial path, whose
    edges link each node to the next, in order, from the expected start to the
    expected end. q1: PR 42 and the pod are the two ends (either way round).
    q2: the Alert, then the pod, then PR 42 last. q3: the payments Event or
    Pod first, and the chain holds the payments Pod and an ImageTag.

    Works on a graph_path result (``edges``) and on a ledger record
    (``hops``); edges keep their stored direction, so either way counts."""
    nodes_raw, edges = _chain(result)
    if not (result.get("found") or (restarting and result.get("partial"))):
        return False
    nodes = [_ref(n) for n in nodes_raw]
    if len(nodes) < 2 or len(edges) != len(nodes) - 1:
        return False
    if not restarting and any(
        n["type"] == "Commit" and n["key"] != COMMIT_SHA for n in nodes
    ):
        # q1/q2: a self-consistent foreign or wrong Commit is not the
        # fixture's commit. _ref keeps foreign keys unstripped, so only the
        # expected SHA (bare or demo/shop-qualified) compares equal.
        return False
    # _ref strips the repo qualifier for old transcripts; qualify bare ends
    # back to the expected identity so links and node pairs compare equal.
    refs = {json.dumps(n, sort_keys=True): n for n in nodes}

    def end(node):
        ref = _ref(node)
        return refs.get(json.dumps(ref, sort_keys=True), ref)

    links = {(json.dumps(end(e.get("from")), sort_keys=True), json.dumps(end(e.get("to")), sort_keys=True))
             for e in edges}
    for a, b in zip(nodes, nodes[1:]):
        pair = (json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        if pair not in links and pair[::-1] not in links:
            return False
    if restarting:
        payments = {"type": "Pod", "key": "shop/payments-9a1b"}
        start_ok = nodes[0] == payments or (
            nodes[0]["type"] == "Event" and "payments" in nodes[0]["key"]
        )
        return (
            start_ok
            and payments in nodes
            and any(n["type"] == "ImageTag" for n in nodes)
        )
    if alert_start:
        return (
            nodes[0]["type"] == "Alert" and nodes[-1] == PR
            and POD in nodes and nodes.index(POD) < len(nodes) - 1
        )
    return {json.dumps(nodes[0], sort_keys=True), json.dumps(nodes[-1], sort_keys=True)} == {
        json.dumps(PR, sort_keys=True), json.dumps(POD, sort_keys=True)
    }


def check_question(qdir: Path) -> list[tuple[str, bool, str]]:
    checks: list[tuple[str, bool, str]] = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    q2 = qdir.name == "q2"
    q3 = qdir.name == "q3"
    exit_code = (qdir / "exit_code").read_text().strip() if (qdir / "exit_code").is_file() else "?"
    check("claude exited 0", exit_code == "0", f"exit {exit_code}")

    events = _events(qdir / "transcript.jsonl")
    result = next((e for e in reversed(events) if e.get("type") == "result"), {})
    check(
        "claude result is success",
        result.get("subtype") == "success" and result.get("is_error") is False,
        f"subtype={result.get('subtype')} is_error={result.get('is_error')}",
    )
    answer = result.get("result") or ""

    init = next((e for e in events if e.get("subtype") == "init"), {})
    tools = init.get("tools") or []
    check(
        "only proxy tools available",
        tools and all(t.startswith(PREFIX) for t in tools),
        f"{len(tools)} tools; plugins: "
        + ", ".join(p.get("name", "?") for p in init.get("plugins") or []),
    )

    calls, names = [], {}
    for event in events:
        if event.get("type") != "assistant":
            continue
        for block in event["message"].get("content", []):
            if block.get("type") == "tool_use" and block.get("name", "").startswith(PREFIX):
                name = block["name"][len(PREFIX):]
                calls.append((name, block.get("input") or {}))
                names[block.get("id")] = name
    path_results = []
    for event in events:
        if event.get("type") != "user":
            continue
        for block in event["message"].get("content", []):
            if block.get("type") == "tool_result" and names.get(block.get("tool_use_id")) == "graph_path":
                try:
                    path_results.append(json.loads(_result_text(block.get("content"))))
                except (json.JSONDecodeError, TypeError):
                    pass

    tool_names = [n for n, _ in calls]
    upstream = [n for n in tool_names if n not in LOCAL]
    check("at least one upstream tool call", upstream, ", ".join(upstream))
    check("graph_path called", "graph_path" in tool_names, f"{tool_names.count('graph_path')}x")

    if q2:
        grafana = [a for n, a in calls if n == "grafana_alerting_rules_read"]
        check("Grafana list called", any(a.get("operation") == "list" for a in grafana))
        check(
            "CheckoutHigh5xx found and read",
            any(a.get("operation") == "get" and a.get("rule_uid") == ALERT_RULE_UID for a in grafana),
        )

    if q3:
        check(
            "failure evidence read (events_list or payments pods_get)",
            any(n == "kubernetes_events_list" or (
                n == "kubernetes_pods_get" and a.get("name") == "payments-9a1b"
                and a.get("namespace", "shop") == "shop"
            ) for n, a in calls),
        )
    good = [r for r in path_results if _connects(r, q2, q3)]
    if q3:
        check(
            "graph_path found or partial path "
            "(payments Event or Pod -> Pod + ImageTag)",
            good,
            f"{len(path_results)} results",
        )
    else:
        want = ("Alert -> " if q2 else "") + "PR 42 + pod shop/checkout-7f9c"
        check(f"graph_path found a path ({want})", good, f"{len(path_results)} results")

    # This run's ledger only: files written after Claude started.
    started = float((qdir / "started_at").read_text()) if (qdir / "started_at").is_file() else float("inf")
    records = []
    for path in (qdir / "evidence").glob("*/answers.jsonl"):
        if path.stat().st_mtime >= started:
            records += [json.loads(line) for line in path.read_text().splitlines()]
    ledger_ok = [
        r for r in records
        if r.get("record") == "answer_path"
        and _connects(r, q2, q3)
        and any(
            [_ref(n) for n in r.get("nodes", [])] == [_ref(n) for n in _chain(g)[0]]
            for g in good
        )
    ]
    check(
        "this run's ledger has that answer_path",
        ledger_ok,
        f"{len(records)} fresh records, "
        f"{sum(bool(r.get('found') or r.get('partial')) for r in records)} with a path",
    )

    def canon(diagram: str) -> str:
        # '#35;' is Mermaid's entity for '#': agents copying the diagram
        # sometimes write the literal character. Equal only inside quoted
        # labels; ids, edges and all other syntax stay exact.
        return QUOTED.sub(lambda m: m.group(0).replace("#35;", "#"), diagram.strip())

    fences = [canon(body) for body in MERMAID.findall(answer)]
    diagrams = {canon(_mermaid_of(g)) for g in good} - {""}
    check(
        "answer has a complete mermaid block matching that path",
        any(f in diagrams for f in fences),
        f"{len(fences)} complete fence(s)",
    )
    if q3:
        check("answer names the payments pod", "payments-9a1b" in answer)
    else:
        check("answer names PR 42", re.search(r"(PR|pull request)\s*#?\s*42\b", answer, re.I))
        check("answer names the checkout pod", "checkout-7f9c" in answer)
    check("answer says linked", re.search(r"\blink(s|ed|ing)?\b", answer, re.I))
    claims = causal_claims(answer)
    check("answer claims no cause (heuristic)", not claims, " | ".join(claims)[:300])
    return checks


def main(out: str, expected: list[str] | None = None) -> int:
    """Check every ``qN`` run under ``out``. ``expected`` names the runs that
    were selected (``q1 q2``); each must exist. With none named, at least one
    run must. Zero runs is never a pass."""
    failed = 0
    qdirs = sorted(p for p in Path(out).glob("q*") if p.is_dir())
    names = [p.name for p in qdirs]
    missing = [name for name in expected or [] if name not in names]
    if not qdirs or missing:
        print(f"ACCEPTANCE FAILED: no run for {', '.join(missing) or 'any question'} in {out}")
        return 1
    for qdir in qdirs:
        question = (qdir / "question.txt").read_text().strip() if (qdir / "question.txt").is_file() else "?"
        print(f"{qdir.name}: {question}")
        for name, ok, detail in check_question(qdir):
            failed += not ok
            print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        events = _events(qdir / "transcript.jsonl")
        answer = next((e.get("result") or "" for e in reversed(events) if e.get("type") == "result"), "")
        (qdir / "answer.md").write_text(answer + "\n")
        print(f"--- final answer ({qdir / 'answer.md'}) ---\n{answer}\n---")
    print("ACCEPTANCE " + ("PASSED" if not failed else f"FAILED: {failed} check(s)"))
    print("Semantic review is still needed: the cause check is a heuristic.")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: acceptance_check.py <out-dir> [q1 q2 ...]")
    sys.exit(main(sys.argv[1], sys.argv[2:]))
