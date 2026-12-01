"""The answer in chat: graph_path's Mermaid diagram and the server instructions."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace

import pytest
from fastmcp import Client

from karto.config import RepositoryEntry, load_settings
from karto.connections import LiveSession
from karto.graph_tools import path_mermaid
from test_graph_path import ALERT, ROOT, SHA, _drive, _release_calls

NODE = re.compile(r'    (n\d+)\["([^"\n]*)"\]')
EDGE = re.compile(r'    (n\d+) (-->|-\.->)\|"([^"\n]*)"\| (n\d+)')


def _decode(text):
    return re.sub(r"#(\d+);", lambda m: chr(int(m.group(1))), text)


def _parse(mermaid):
    """Parse the diagram back; every line must be one of the three shapes."""
    lines = mermaid.split("\n")
    assert lines[0] == "flowchart LR"
    nodes, edges = {}, []
    for line in lines[1:]:
        if match := NODE.fullmatch(line):
            nodes[match[1]] = match[2]
        elif match := EDGE.fullmatch(line):
            edges.append((match[1], match[2], match[3], match[4]))
        else:
            raise AssertionError(f"unexpected Mermaid line: {line!r}")
    return nodes, edges


def test_incident_path_diagram(tmp_path):
    calls = _release_calls() + [
        ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": "checkout-high-5xx"})
    ]
    _, answer = _drive(tmp_path, calls, {"start": f"Alert:{ALERT}", "end_type": "PullRequest"})
    nodes, edges = _parse(answer["mermaid"])
    short = SHA[:7]
    assert nodes == {
        "n0": "Alert CheckoutHigh5xx/shop/checkout-7f9c<br/>2026-11-15T10:05:00Z",
        "n1": "Pod shop/checkout-7f9c<br/>2026-11-15T10:03:00Z",
        "n2": f"ImageTag ghcr.io/demo/shop-checkout:{short}",
        # The repository-qualified keys: the SHA keeps its repository and
        # shortens; the Mermaid source entity-encodes "#" (#35;).
        "n3": f"Commit demo/shop@{short}<br/>2026-11-15T10:01:00Z",
        "n4": "PullRequest demo/shop#35;42<br/>2026-11-15T10:01:00Z",
    }
    # Stored direction; FIRED_ON, BUILT_FROM and MERGED_VIA are join edges.
    assert edges == [
        ("n0", "-.->", "FIRED_ON", "n1"),
        ("n1", "-->", "RUNS_IMAGE", "n2"),
        ("n2", "-.->", "BUILT_FROM", "n3"),
        ("n3", "-.->", "MERGED_VIA", "n4"),
    ]
    assert SHA not in answer["mermaid"]


def test_release_path_diagram_keeps_stored_direction(tmp_path):
    _, answer = _drive(tmp_path, _release_calls(), {"start": "PullRequest:42", "end_type": "Pod"})
    _, edges = _parse(answer["mermaid"])
    # Traversal runs PullRequest -> Pod, but every edge points as stored.
    assert [(e[0], e[2], e[3]) for e in edges] == [
        ("n1", "MERGED_VIA", "n0"),
        ("n2", "BUILT_FROM", "n1"),
        ("n3", "RUNS_IMAGE", "n2"),
    ]


def test_hostile_keys_are_encoded_and_round_trip():
    nasty = [
        'a"b',
        "x]y[z",
        "p|q",
        "a-->b",
        "line1\nline2",
        "<script>alert(1)</script>",
        "#quot; & `tick` {c} (d) ;",
    ]
    nodes = [
        {"type": "Pod", "key": key, "time": '10:00"]\nclick n0 call evil()'}
        for key in nasty
    ]
    edges = [
        {"type": 'R"]|x', "from": nodes[i], "to": nodes[i + 1], **({"join_key": "k"} if i % 2 else {})}
        for i in range(len(nodes) - 1)
    ]
    mermaid = path_mermaid(nodes, edges)
    parsed_nodes, parsed_edges = _parse(mermaid)
    assert len(mermaid.split("\n")) == 1 + len(nodes) + len(edges)
    for index, key in enumerate(nasty):
        label, time_text = parsed_nodes[f"n{index}"].split("<br/>")
        assert _decode(label) == f"Pod {key}"
        assert _decode(time_text) == nodes[index]["time"]
    assert all(_decode(e[2]) == 'R"]|x' for e in parsed_edges)
    # The injected "click" text stays inside its quoted label: the newline
    # before it is encoded, so it can never start a Mermaid statement.
    for raw in ("<script", "-->b", "`", "\nclick"):
        assert raw not in mermaid.replace(" -->|", "")
    assert "a#45;" not in mermaid  # '-' is safe inside quotes and kept readable
    assert 'Pod #60;script#62;' in mermaid


def test_no_mermaid_without_a_path(tmp_path):
    _, answer = _drive(
        tmp_path, _release_calls()[:1], {"start": "PullRequest:42", "end_type": "Pod"}
    )
    assert not answer["found"]
    assert "mermaid" not in answer
    # A partial answer carries its own diagram, under partial.
    assert answer["partial"]["mermaid"]
    assert not answer["partial"]["edges"]


@pytest.mark.parametrize("repository", [None, "Demo/Shop"])
def test_initialize_sends_instructions_and_lists_both_tools(tmp_path, repository):
    settings = replace(
        load_settings(ROOT / "proxy.yaml"),
        evidence_root=tmp_path,
        repositories=(RepositoryEntry(repository.lower(), "app"),) if repository else (),
    )
    live = LiveSession(settings)

    async def scenario():
        # Legacy mode: the classic initialize handshake MCP clients such as
        # Claude Code use, so the instructions arrive in InitializeResult.
        async with Client(live.front, mode="legacy") as client:
            tools = {tool.name for tool in await client.list_tools()}
            return client.initialize_result.instructions, tools

    try:
        instructions, tools = asyncio.run(scenario())
    finally:
        live.close()
    assert {"graph_path", "new_session", "fix_scope"} <= tools
    assert "graph_path" in instructions and "new_session" in instructions
    assert "```mermaid" in instructions and "linked" in instructions
    assert "before graph_path" in instructions
    assert "Pod:namespace/name" in instructions
    assert "Alert:alertname/namespace/pod" in instructions
    # The investigation steps, the "fix it" paragraph, then the read-only
    # policy line. Both text blocks stay short.
    from karto.connections import AGENT_INSTRUCTIONS, FIX_IT_INSTRUCTIONS
    from karto.policy import INSTRUCTIONS

    repository_guidance = "\nGitHub reads are limited to demo/shop." if repository else ""
    assert instructions == (
        AGENT_INSTRUCTIONS + "\n" + FIX_IT_INSTRUCTIONS + "\n" + INSTRUCTIONS + repository_guidance
    )
    assert len(AGENT_INSTRUCTIONS.split()) <= 200
    assert len(FIX_IT_INSTRUCTIONS.split()) <= 150
    # The "fix it" paragraph: fix_scope first, a proposal with commands, and
    # the plain statement that nothing was written.
    assert "fix_scope" in FIX_IT_INSTRUCTIONS
    assert "action_check" in FIX_IT_INSTRUCTIONS
    assert "do not retry" in FIX_IT_INSTRUCTIONS
    assert "git revert" in FIX_IT_INSTRUCTIONS
    assert "nothing was written" in FIX_IT_INSTRUCTIONS
    assert "not a proven cause" in FIX_IT_INSTRUCTIONS


def test_unknown_start_key_hints_name_the_real_keys(tmp_path):
    calls = _release_calls() + [
        ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": "checkout-high-5xx"})
    ]
    _, answer = _drive(
        tmp_path, calls, {"start": "Alert:CheckoutHigh5xx", "end_type": "PullRequest"}
    )
    assert not answer["found"]
    [hint] = answer["hints"]
    assert hint["candidates"] == [f"Alert:{ALERT}"]
    assert f"Alert:{ALERT}" in hint["hint"] and hint["produced_by"] == "grafana"


def test_unknown_start_hint_never_echoes_the_agent_key(tmp_path):
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    _, answer = _drive(tmp_path, [], {"start": f"Alert:{secret}", "end_type": "Pod"})
    [hint] = answer["hints"]
    assert secret not in json.dumps(answer["hints"])
    assert hint["candidates"] == [] and "no Alert records" in hint["hint"]


def test_long_labels_are_cut_with_an_ellipsis_and_the_diagram_stays_small():
    from karto.graph_tools import HARD_MAX_HOPS, MAX_LABEL_CHARS

    key = "k" * 200
    nodes = [{"type": "Pod", "key": key, "time": "t" * 200}]
    label, time_text = _parse(path_mermaid(nodes, []))[0]["n0"].split("<br/>")
    assert _decode(label) == f"Pod {key}"[: MAX_LABEL_CHARS - 1] + "…"
    assert len(_decode(time_text)) == MAX_LABEL_CHARS
    assert nodes[0]["key"] == key  # the full key is untouched
    # Worst case: the most nodes a path can have, every character a
    # 9-character entity code. Mermaid's default maxTextSize is 50,000.
    worst = [{"type": "Pod", "key": f"{i}" + "\U0010ffff" * 500, "time": "\U0010ffff" * 500}
             for i in range(HARD_MAX_HOPS + 1)]
    edges = [{"type": "\U0010ffff" * 500, "from": a, "to": b} for a, b in zip(worst, worst[1:])]
    assert len(path_mermaid(worst, edges)) < 50_000


def test_encoding_targets_mermaid_default_html_labels():
    # Default flowchart mode (htmlLabels on) renders entity codes and <br/>;
    # labels never carry raw non-ASCII or a raw quote.
    mermaid = path_mermaid([{"type": "Pod", "key": 'café \U0001f600 "q"', "time": "10:00"}], [])
    assert '["Pod caf#233; #128512; #34;q#34;<br/>10:00"]' in mermaid
    assert all(ord(ch) < 128 for ch in mermaid)
