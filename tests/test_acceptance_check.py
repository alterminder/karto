"""Offline tests for the agent-acceptance checker: no Claude calls.

A synthetic q2 run passes; each way a failed investigation could slip
through must FAIL.
"""

from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

from karto.graph_tools import path_mermaid

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("acceptance_check", ROOT / "scripts" / "acceptance_check.py")
checker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(checker)

P = "mcp__karto__"
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
NODES = [
    {"type": "Alert", "key": "CheckoutHigh5xx/shop/checkout-7f9c", "time": "2026-11-15T10:05:00Z"},
    {"type": "Pod", "key": "shop/checkout-7f9c", "time": "2026-11-15T10:03:00Z"},
    {"type": "ImageTag", "key": SHA},
    {"type": "Commit", "key": SHA, "time": "2026-11-15T10:01:00Z"},
    {"type": "PullRequest", "key": "42", "time": "2026-11-15T10:01:00Z"},
]
EDGES = [
    {"type": t, "from": NODES[a], "to": NODES[b], **({"join_key": "k"} if j else {})}
    for t, a, b, j in [
        ("FIRED_ON", 0, 1, True), ("RUNS_IMAGE", 1, 2, False),
        ("BUILT_FROM", 2, 3, True), ("MERGED_VIA", 3, 4, True),
    ]
]
MERMAID = path_mermaid(NODES, EDGES)
FOUND = {"found": True, "nodes": NODES, "edges": EDGES, "mermaid": MERMAID, "hints": []}
GOOD_ANSWER = (
    "The checkout alert is linked to PR #42 through pod checkout-7f9c.\n\n"
    f"```mermaid\n{MERMAID}\n```\n\n"
    "This is a link by records and timing, not a proven cause."
)


def _tool_use(i, name, args):
    return {"type": "tool_use", "id": f"t{i}", "name": P + name, "input": args}


def _write_run(
    qdir: Path,
    *,
    answer=GOOD_ANSWER,
    path_result=FOUND,
    ledger_found=True,
    ledger_partial=False,
    result_extra=None,
    exit_code="0",
    stale=False,
    tool_uses=None,
):
    qdir.mkdir(parents=True)
    (qdir / "question.txt").write_text("checkout is throwing 500s, what changed?\n")
    (qdir / "exit_code").write_text(exit_code + "\n")
    uses = [
        _tool_use(0, "grafana_alerting_rules_read", {"operation": "list"}),
        _tool_use(1, "grafana_alerting_rules_read", {"operation": "get", "rule_uid": "checkout-high-5xx"}),
        _tool_use(2, "graph_path", {"start": f"Alert:{NODES[0]['key']}", "end_type": "PullRequest"}),
    ]
    if tool_uses is not None:
        uses = tool_uses
    events = [
        {"type": "system", "subtype": "init", "tools": [u["name"] for u in uses], "plugins": []},
        {"type": "assistant", "message": {"content": uses}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t2", "content": [{"type": "text", "text": json.dumps(path_result)}]}
        ]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": answer, **(result_extra or {})},
    ]
    (qdir / "transcript.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    if ledger_partial:
        chain = path_result.get("partial", {})
    elif ledger_found:
        chain = path_result
    else:
        chain = {}
    record = {
        "record": "answer_path",
        "found": ledger_found,
        "partial": bool(ledger_partial),
        "nodes": [{"type": n["type"], "key": n["key"]} for n in chain.get("nodes", [])],
        "hops": [
            {"edge_type": e["type"], "from": e["from"], "to": e["to"]}
            for e in chain.get("edges", [])
        ],
    }
    answers = qdir / "evidence" / "run1" / "answers.jsonl"
    answers.parent.mkdir(parents=True)
    answers.write_text(json.dumps(record) + "\n")
    now = time.time()
    if stale:
        os.utime(answers, (now - 3600, now - 3600))
    (qdir / "started_at").write_text(f"{now - 60:.0f}\n")
    return qdir


def _failed(qdir):
    return [name for name, ok, _ in checker.check_question(qdir) if not ok]


# Repository-qualified identities (config-lineage design): Commit keys are
# "owner/repo@sha" and PullRequest keys "owner/repo#number". This is the
# current format of every graph_path result and ledger record.
Q_NODES = [
    dict(n, key=f"demo/shop@{SHA}" if n["type"] == "Commit"
         else "demo/shop#42" if n["type"] == "PullRequest" else n["key"])
    for n in NODES
]
Q_EDGES = [
    dict(e, **{"from": Q_NODES[a], "to": Q_NODES[b]})
    for e, (a, b) in zip(EDGES, [(0, 1), (1, 2), (2, 3), (3, 4)])
]
Q_MERMAID = path_mermaid(Q_NODES, Q_EDGES)
Q_FOUND = {"found": True, "nodes": Q_NODES, "edges": Q_EDGES, "mermaid": Q_MERMAID, "hints": []}


def test_current_format_run_passes(tmp_path):
    # The bare-key expectation failed 3 checks on a correct qualified run:
    # the path, its ledger record and the matching Mermaid block.
    answer = GOOD_ANSWER.replace(MERMAID, Q_MERMAID)
    assert _failed(_write_run(tmp_path / "q2", answer=answer, path_result=Q_FOUND)) == []


def test_current_format_q1_run_passes(tmp_path):
    nodes, edges = Q_NODES[1:], Q_EDGES[1:]
    mermaid = path_mermaid(nodes, edges)
    result = {"found": True, "nodes": nodes, "edges": edges, "mermaid": mermaid}
    answer = (
        "PR #42 (demo/shop#42) is linked to pod checkout-7f9c.\n"
        f"```mermaid\n{mermaid}\n```\nA link by records, not a proven cause."
    )
    uses = [_tool_use(0, "github_pull_request_read",
                      {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42}),
            _tool_use(2, "graph_path", {"start": "PullRequest:demo/shop#42", "end_type": "Pod"})]
    assert _failed(_write_run(tmp_path / "q1", answer=answer, path_result=result, tool_uses=uses)) == []


@pytest.mark.parametrize("commit_key", [
    "other/repo@" + SHA,          # self-consistent foreign repository
    "demo/shop@" + "a" * 40,      # wrong SHA, qualified
    "a" * 40,                     # wrong SHA, bare (old transcript form)
])
def test_a_foreign_or_wrong_commit_fails(tmp_path, commit_key):
    # Nodes, edges, ledger and diagram all agree with each other; only the
    # Commit identity is not the fixture's demo/shop commit.
    nodes = [dict(n, key=commit_key) if n["type"] == "Commit" else n for n in Q_NODES]
    edges = [dict(e, **{"from": nodes[a], "to": nodes[b]})
             for e, (a, b) in zip(EDGES, [(0, 1), (1, 2), (2, 3), (3, 4)])]
    mermaid = path_mermaid(nodes, edges)
    result = {"found": True, "nodes": nodes, "edges": edges, "mermaid": mermaid}
    answer = GOOD_ANSWER.replace(MERMAID, mermaid)
    failed = _failed(_write_run(tmp_path / "q2", answer=answer, path_result=result))
    assert "graph_path found a path (Alert -> PR 42 + pod shop/checkout-7f9c)" in failed
    assert "this run's ledger has that answer_path" in failed


def test_copied_mermaid_with_a_literal_hash_passes(tmp_path):
    # Agents copying the diagram sometimes write '#' where the proxy emitted
    # the Mermaid entity '#35;'; inside quoted labels the two spellings are
    # the same diagram.
    answer = GOOD_ANSWER.replace(MERMAID, Q_MERMAID.replace("#35;", "#"))
    assert _failed(_write_run(tmp_path / "q2", answer=answer, path_result=Q_FOUND)) == []


def test_mermaid_hash_normalization_does_not_excuse_changed_edges(tmp_path):
    copied = Q_MERMAID.replace("#35;", "#").replace("n3 -.->", "n9 -.->")
    answer = GOOD_ANSWER.replace(MERMAID, copied)
    assert "answer has a complete mermaid block matching that path" in _failed(
        _write_run(tmp_path / "q2", answer=answer, path_result=Q_FOUND))


def test_a_qualified_pr_from_another_repository_fails(tmp_path):
    # The qualifier is the identity: another repo's PR 42 is not this PR.
    nodes = [dict(n, key="other/repo#42") if n["type"] == "PullRequest" else n for n in Q_NODES]
    edges = [dict(e, to=nodes[4]) if e["to"]["type"] == "PullRequest" else e for e in Q_EDGES]
    mermaid = path_mermaid(nodes, edges)
    result = {"found": True, "nodes": nodes, "edges": edges, "mermaid": mermaid}
    answer = GOOD_ANSWER.replace(MERMAID, mermaid)
    failed = _failed(_write_run(tmp_path / "q2", answer=answer, path_result=result))
    assert "graph_path found a path (Alert -> PR 42 + pod shop/checkout-7f9c)" in failed
    assert "this run's ledger has that answer_path" in failed


@pytest.mark.parametrize("statement", [
    "The checkout alert is linked to PR #42 through pod checkout-7f9c.",
    "The checkout alert links to PR #42 through pod checkout-7f9c.",
    "The link joins the checkout alert to PR #42 through pod checkout-7f9c.",
    "Linking the checkout alert to PR #42 passes through pod checkout-7f9c.",
])
def test_a_good_synthetic_run_passes(tmp_path, statement):
    answer = statement + f"\n```mermaid\n{MERMAID}\n```\nThis does not prove cause."
    assert _failed(_write_run(tmp_path / "q2", answer=answer)) == []


@pytest.mark.parametrize(
    "kwargs,failing",
    [
        ({"result_extra": {"subtype": "error_during_execution", "is_error": True}}, "claude result is success"),
        ({"exit_code": "1"}, "claude exited 0"),
        ({"path_result": {"found": False, "nodes": [], "edges": [], "hints": []}, "ledger_found": False},
         "graph_path found a path (Alert -> PR 42 + pod shop/checkout-7f9c)"),
        ({"stale": True}, "this run's ledger has that answer_path"),
        ({"answer": "PR 42 is linked to checkout-7f9c. ```mermaid"},
         "answer has a complete mermaid block matching that path"),
        ({"answer": "PR 42 is linked to checkout-7f9c.\n```mermaid\n```"},
         "answer has a complete mermaid block matching that path"),
        ({"answer": GOOD_ANSWER.replace("n3 -.->", "n9 -.->")},
         "answer has a complete mermaid block matching that path"),
        ({"answer": GOOD_ANSWER.replace("linked", "connected").replace("a link", "evidence")},
         "answer says linked"),
    ],
)
def test_failed_investigations_fail(tmp_path, kwargs, failing):
    assert failing in _failed(_write_run(tmp_path / "q2", **kwargs))


def test_a_path_that_does_not_start_at_the_alert_fails_q2(tmp_path):
    from_pod = dict(FOUND, nodes=NODES[1:])
    assert any(
        name.startswith("graph_path found a path")
        for name in _failed(_write_run(tmp_path / "q2", path_result=from_pod))
    )


@pytest.mark.parametrize(
    "claim",
    [
        "PR #42 caused the 500s, not the deploy tooling.",
        "The 500s were caused by PR #42.",
        "PR #42 is responsible.",
        "The cause is PR #42.",
        "The 500s are because of PR 42.",
        "This is the root cause of the outage.",
    ],
)
def test_explicit_causal_claims_fail(tmp_path, claim):
    run = _write_run(tmp_path / "q2", answer=GOOD_ANSWER + "\n" + claim)
    assert "answer claims no cause (heuristic)" in _failed(run)


@pytest.mark.parametrize(
    "text",
    [
        "This is a link by records and timing, not a proven cause.",
        "This path does not establish that PR #42 caused the 500s.",
        "Rolling back is one test of whether #42 is responsible.",
        "A rollback is an unverified hypothesis; the path alone is not proof of cause.",
    ],
)
def test_negated_or_hedged_cause_passes(text):
    assert checker.causal_claims(text) == []


def test_disconnected_nodes_fail(tmp_path):
    # The expected nodes are all present, but no edge links them.
    loose = dict(FOUND, edges=[], mermaid=path_mermaid(NODES, []))
    answer = GOOD_ANSWER.replace(MERMAID, loose["mermaid"])
    failed = _failed(_write_run(tmp_path / "q2", path_result=loose, answer=answer))
    assert "graph_path found a path (Alert -> PR 42 + pod shop/checkout-7f9c)" in failed
    assert "this run's ledger has that answer_path" in failed


def test_nodes_out_of_path_order_fail(tmp_path):
    # Edges exist, but the node list does not follow them (PR 42 in the middle).
    shuffled = [NODES[0], NODES[4], NODES[2], NODES[3], NODES[1]]
    bad = dict(FOUND, nodes=shuffled, mermaid=path_mermaid(shuffled, EDGES))
    answer = GOOD_ANSWER.replace(MERMAID, bad["mermaid"])
    failed = _failed(_write_run(tmp_path / "q2", path_result=bad, answer=answer))
    assert "graph_path found a path (Alert -> PR 42 + pod shop/checkout-7f9c)" in failed


@pytest.mark.parametrize("upstream", ["kubernetes_events_list", "kubernetes_pods_get"])
@pytest.mark.parametrize("from_event", [True, False])
def test_restart_question_accepts_connected_payments_evidence(tmp_path, upstream, from_event):
    nodes = [{"type": "Event", "key": "shop/payments-9a1b/BackOff"},
             {"type": "Pod", "key": "shop/payments-9a1b"},
             {"type": "ImageTag", "key": "40c4770202821f32b6da336e22f1dfb6263e542f"}]
    edges = [{"type": "EVENT_ON", "from": nodes[0], "to": nodes[1]},
             {"type": "RUNS_IMAGE", "from": nodes[1], "to": nodes[2]}]
    if not from_event:
        nodes, edges = nodes[1:], edges[1:]
    mermaid = path_mermaid(nodes, edges)
    result = {"found": True, "nodes": nodes, "edges": edges, "mermaid": mermaid}
    answer = f"Pod payments-9a1b is linked to restart evidence.\n```mermaid\n{mermaid}\n```"
    uses = [_tool_use(0, upstream, {"namespace": "shop", "name": "payments-9a1b"}),
            _tool_use(2, "graph_path", {"start": f"{nodes[0]['type']}:{nodes[0]['key']}", "end_type": "ImageTag"})]
    assert _failed(_write_run(tmp_path / "q3", answer=answer, path_result=result, tool_uses=uses)) == []


@pytest.mark.parametrize("wrong", ["no_status_read", "other_pod", "disconnected"])
def test_restart_question_rejects_missing_or_unrelated_failure_evidence(tmp_path, wrong):
    nodes = [{"type": "Pod", "key": "shop/payments-9a1b"}, {"type": "ImageTag", "key": SHA}]
    edges = [{"type": "RUNS_IMAGE", "from": nodes[0], "to": nodes[1]}]
    upstream = "kubernetes_pods_list" if wrong == "no_status_read" else "kubernetes_events_list"
    if wrong == "other_pod":
        nodes[0] = {"type": "Pod", "key": "shop/checkout-7f9c"}
        edges[0]["from"] = nodes[0]
    if wrong == "disconnected":
        edges = []
    mermaid = path_mermaid(nodes, edges)
    result = {"found": True, "nodes": nodes, "edges": edges, "mermaid": mermaid}
    uses = [_tool_use(0, upstream, {"namespace": "shop"}), _tool_use(2, "graph_path", {})]
    answer = f"Pod payments-9a1b is linked.\n```mermaid\n{mermaid}\n```"
    failed = _failed(_write_run(tmp_path / "q3", answer=answer, path_result=result, tool_uses=uses))
    expected = "failure evidence read (events_list or payments pods_get)" if wrong == "no_status_read" else "graph_path found or partial path (payments Event or Pod -> Pod + ImageTag)"
    assert expected in failed


def _payments_result(nodes, edges):
    mermaid = path_mermaid(nodes, edges)
    return {
        "found": False,
        "partial": {"nodes": nodes, "edges": edges, "mermaid": mermaid},
    }, mermaid


def test_restart_question_accepts_a_partial_path(tmp_path):
    # The image tag's commit is not fetched: the reachable chain (Pod and its
    # ImageTag) is partial and still passes, with its Mermaid block.
    nodes = [
        {"type": "Pod", "key": "shop/payments-9a1b"},
        {"type": "ImageTag", "key": "40c4770202821f32b6da336e22f1dfb6263e542f"},
    ]
    edges = [{"type": "RUNS_IMAGE", "from": nodes[0], "to": nodes[1]}]
    result, mermaid = _payments_result(nodes, edges)
    answer = (
        "Pod payments-9a1b is linked to its image tag; the commit was not fetched.\n"
        f"```mermaid\n{mermaid}\n```"
    )
    uses = [
        _tool_use(0, "kubernetes_pods_get", {"namespace": "shop", "name": "payments-9a1b"}),
        _tool_use(2, "graph_path", {"start": "Pod:shop/payments-9a1b", "end_type": "Commit"}),
    ]
    assert _failed(_write_run(
        tmp_path / "q3", answer=answer, path_result=result, tool_uses=uses,
        ledger_found=False, ledger_partial=True,
    )) == []


def test_restart_question_accepts_a_partial_path_from_the_payments_event(tmp_path):
    nodes = [
        {"type": "Event", "key": "shop/payments-9a1b/BackOff"},
        {"type": "Pod", "key": "shop/payments-9a1b"},
        {"type": "ImageTag", "key": "40c4770202821f32b6da336e22f1dfb6263e542f"},
    ]
    edges = [
        {"type": "EVENT_ON", "from": nodes[0], "to": nodes[1]},
        {"type": "RUNS_IMAGE", "from": nodes[1], "to": nodes[2]},
    ]
    result, mermaid = _payments_result(nodes, edges)
    answer = f"The payments event is linked to pod payments-9a1b and its image.\n```mermaid\n{mermaid}\n```"
    uses = [
        _tool_use(0, "kubernetes_events_list", {"namespace": "shop"}),
        _tool_use(2, "graph_path", {"start": "Event:shop/payments-9a1b/BackOff", "end_type": "Commit"}),
    ]
    assert _failed(_write_run(
        tmp_path / "q3", answer=answer, path_result=result, tool_uses=uses,
        ledger_found=False, ledger_partial=True,
    )) == []


def test_restart_question_rejects_a_partial_path_without_the_image_tag(tmp_path):
    nodes = [{"type": "Pod", "key": "shop/payments-9a1b"}]
    result, mermaid = _payments_result(nodes, [])
    answer = f"Pod payments-9a1b is linked to nothing else fetched.\n```mermaid\n{mermaid}\n```"
    uses = [
        _tool_use(0, "kubernetes_pods_get", {"namespace": "shop", "name": "payments-9a1b"}),
        _tool_use(2, "graph_path", {"start": "Pod:shop/payments-9a1b", "end_type": "Commit"}),
    ]
    failed = _failed(_write_run(
        tmp_path / "q3", answer=answer, path_result=result, tool_uses=uses,
        ledger_found=False, ledger_partial=True,
    ))
    assert "graph_path found or partial path (payments Event or Pod -> Pod + ImageTag)" in failed


def test_q2_does_not_accept_a_partial_path(tmp_path):
    nodes = [{"type": "Pod", "key": "shop/checkout-7f9c"}, {"type": "ImageTag", "key": SHA}]
    edges = [{"type": "RUNS_IMAGE", "from": nodes[0], "to": nodes[1]}]
    result, mermaid = _payments_result(nodes, edges)
    answer = f"Pod checkout-7f9c is linked to its image tag.\n```mermaid\n{mermaid}\n```"
    failed = _failed(_write_run(
        tmp_path / "q2", answer=answer, path_result=result,
        ledger_found=False, ledger_partial=True,
    ))
    assert "graph_path found a path (Alert -> PR 42 + pod shop/checkout-7f9c)" in failed


def test_zero_runs_or_missing_selected_runs_fail(tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert checker.main(str(empty)) == 1
    assert checker.main(str(tmp_path / "does-not-exist")) == 1
    _write_run(tmp_path / "out" / "q2")
    assert checker.main(str(tmp_path / "out"), ["q1", "q2"]) == 1
    assert "no run for q1" in capsys.readouterr().out
    assert checker.main(str(tmp_path / "out"), ["q2"]) == 0
