"""Cut 9: route shapes from past incidents — shape only, never record data.

Covers: shape extraction keeps no record data (planted token and pod-name
checks), counting/aggregation in the startup index, corrupt lines, the
past_routes output and the graph_path past_route suggestion (only when a
matching past route exists)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastmcp import Client

from karto.config import build_runtime
from karto.graph_tools import GraphPathTool
from karto.routes import (
    REMINDER,
    PastRoutesError,
    PastRoutesTool,
    RoutesIndex,
    read_run_routes,
    route_shape,
)

ROOT = Path(__file__).resolve().parents[1]

TOKEN = "tok3n-SECRET-987"
POD_NAME = "planted-pod-xyz"
SHA1 = "d3adbeef" * 5
SHA2 = "c0ffee00" * 5
ALERT = "CheckoutHigh5xx"
ALERT_KEY = f"{ALERT}/planted-ns/{TOKEN}"
POD_KEY = f"shop/{POD_NAME}"


def _seed_graph(runtime) -> None:
    graph = runtime.graph
    graph.upsert_tool_call(
        "c1", src_server="kubernetes", src_tool="pods_get",
        called_at="2026-11-15T10:00:00Z", mapping_rev="rev1",
    )
    graph.upsert_tool_call(
        "c2", src_server="github", src_tool="list_commits",
        called_at="2026-11-15T10:01:00Z", mapping_rev="rev1",
    )
    graph.upsert_node("Alert", ALERT_KEY, {"alertname": ALERT})
    graph.upsert_node("Pod", POD_KEY, {"name": POD_NAME, "namespace": "planted-ns"})
    graph.upsert_node("ImageTag", SHA1, {"tag": SHA1})
    graph.upsert_node("Commit", SHA2, {"sha": SHA2})
    graph.upsert_edge("Alert", ALERT_KEY, "Pod", POD_KEY, "FIRING_ON", "c1")
    graph.upsert_edge(
        "Pod", POD_KEY, "ImageTag", SHA1, "RUNS_IMAGE", "c1",
        {"join_key": "Pod.image -> ImageTag.tag", "join_value": SHA1},
    )
    graph.upsert_edge(
        "ImageTag", SHA1, "Commit", SHA2, "BUILT_FROM", "c2",
        {"join_key": "ImageTag.tag -> Commit.sha", "join_value": SHA2},
    )
    graph.observe("c1", "Alert", ALERT_KEY)
    graph.observe("c1", "Pod", POD_KEY)
    graph.observe("c2", "Commit", SHA2)


def _shape(**over):
    shape = {
        "schema_version": 1,
        "record": "route_shape",
        "outcome": "found",
        "recorded_at": "2026-11-18T10:00:00Z",
        "start": {"type": "Alert", "name": ALERT},
        "types": ["Alert", "Pod", "ImageTag", "Commit"],
        "steps": [
            {"edge_type": "FIRING_ON", "join_rule": None,
             "produced_by": [["kubernetes", "pods_list"]]},
            {"edge_type": "RUNS_IMAGE", "join_rule": "Pod.image -> ImageTag.tag",
             "produced_by": [["kubernetes", "pods_get"]]},
            {"edge_type": "BUILT_FROM", "join_rule": "ImageTag.tag -> Commit.sha",
             "produced_by": [["github", "list_commits"]]},
        ],
        "hints": [],
    }
    shape.update(over)
    return shape


def _write_run(root: Path, run_id: str, shapes) -> Path:
    run = root / run_id
    run.mkdir(parents=True)
    (run / "routes.jsonl").write_text(
        "".join(json.dumps(s, sort_keys=True) + "\n" for s in shapes)
    )
    return run


# -- shape extraction keeps no record data --------------------------------


def test_shape_extraction_keeps_no_record_data(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        _seed_graph(runtime)
        tool = GraphPathTool(runtime.graph, runtime.mapper, runtime.ledger)
        answer = tool(start=f"Alert:{ALERT_KEY}", end={"type": "Commit", "key": SHA2},
                      question="What changed?")
        assert answer["found"] and answer["hints"] == []
    finally:
        runtime.close()
    text = (runtime.ledger.directory / "routes.jsonl").read_text()
    shape = json.loads(text)
    # No keys, pod names, SHAs, namespaces, call ids or questions.
    for leak in (TOKEN, POD_NAME, "planted-ns", SHA1, SHA2, "call_id", "called_at",
                 "What changed?", "shop/"):
        assert leak not in text, leak
    assert shape["outcome"] == "found"
    assert shape["start"] == {"type": "Alert", "name": ALERT}
    assert shape["types"] == ["Alert", "Pod", "ImageTag", "Commit"]
    assert [s["edge_type"] for s in shape["steps"]] == ["FIRING_ON", "RUNS_IMAGE", "BUILT_FROM"]
    assert shape["steps"][1]["join_rule"] == "Pod.image -> ImageTag.tag"
    assert shape["steps"][0]["produced_by"] == [["kubernetes", "pods_get"]]
    assert shape["steps"][2]["produced_by"] == [["github", "list_commits"]]
    assert shape["hints"] == []


def test_shape_extraction_keeps_no_record_data_in_hints_and_missing():
    record = {
        "record": "answer_path", "found": False, "partial": True,
        "answered_at": "2026-11-18T10:00:00Z",
        "start": {"type": "Alert", "key": ALERT_KEY},
        "nodes": [
            {"type": "Alert", "key": ALERT_KEY},
            {"type": "Pod", "key": POD_KEY},
        ],
        "hops": [{
            "edge_type": "FIRING_ON", "from": {"type": "Alert", "key": ALERT_KEY},
            "to": {"type": "Pod", "key": POD_KEY},
            "join_key": None, "join_value": None,
            "calls": [{"call_id": TOKEN, "server": "kubernetes", "tool": "pods_get",
                       "called_at": "2026-11-15T10:00:00Z"}],
        }],
        "hints": [
            {"hint": f"no Commit linked to Pod {POD_KEY} (record not fetched in this session)",
             "from": f"Pod {POD_KEY}", "type": "Commit",
             "rule": "Commit.pr_number -> PullRequest.number", "produced_by": "github"},
            {"hint": "suggestion from past routes, not a cause: next Pod",
             "past_route": {"next_type": "Pod"}, "suggestion": True},
        ],
        "missing": {"hint": f"Commit {SHA1} not fetched; github produces it",
                    "record": f"Commit {SHA1}", "type": "Commit", "value": SHA1,
                    "produced_by": "github", "rule": "Commit.pr_number -> PullRequest.number",
                    "from": {"type": "Pod", "key": POD_KEY}},
    }
    shape = route_shape(record)
    dumped = json.dumps(shape)
    for leak in (TOKEN, POD_NAME, "planted-ns", SHA1, "shop/", "suggestion"):
        assert leak not in dumped, leak
    assert shape["outcome"] == "partial"
    assert shape["start"] == {"type": "Alert", "name": ALERT}
    # The named missing record is kept first, then the dangling hints.
    assert [h["kind"] for h in shape["hints"]] == ["missing", "dangling"]
    assert shape["hints"][0]["type"] == "Commit"
    assert shape["hints"][0]["produced_by"] == "github"
    # The past_route suggestion is a suggestion, not a hint met.
    assert all("past_route" not in h for h in shape["hints"])
    # A no-path answer teaches no route.
    assert route_shape({**record, "partial": False, "found": False}) is None


# -- counting and aggregation ---------------------------------------------


def test_index_counts_and_aggregates_across_runs(tmp_path):
    dangling = {"kind": "dangling", "type": "PullRequest",
                "rule": "Commit.pr_number -> PullRequest.number", "produced_by": "github"}
    _write_run(tmp_path, "a" * 32, [
        _shape(recorded_at="2026-11-18T10:00:00Z"),
        _shape(recorded_at="2026-11-18T12:00:00Z", outcome="partial", hints=[dangling]),
    ])
    _write_run(tmp_path, "b" * 32, [
        _shape(recorded_at="2026-11-18T11:00:00Z"),
        _shape(recorded_at="2026-11-18T11:00:00Z", steps=[
            {"edge_type": "FIRING_ON", "join_rule": None,
             "produced_by": [["kubernetes", "pods_list"]]},
            {"edge_type": "RUNS_IMAGE", "join_rule": "Pod.image -> ImageTag.tag",
             "produced_by": [["kubernetes", "pods_top"]]},
            {"edge_type": "BUILT_FROM", "join_rule": "ImageTag.tag -> Commit.sha",
             "produced_by": [["github", "list_commits"]]},
        ]),
    ])
    index = RoutesIndex.load(tmp_path)
    assert len(index.groups) == 2
    base = index.top("Alert", ALERT)
    assert base.count == 3 and base.found == 2 and base.partial == 1
    assert base.last_seen == "2026-11-18T12:00:00Z"
    assert base.hints == [dangling]
    assert index.count(_shape()) == 3
    groups = index.match("Alert", ALERT)
    assert [g.count for g in groups] == [3, 1]
    assert index.match("Alert", "OtherAlert") == []
    assert index.match("Pod") == []


# -- corrupt lines ---------------------------------------------------------


def test_index_skips_corrupt_lines_with_notes(tmp_path):
    run = _write_run(tmp_path, "c" * 32, [
        _shape(),
        _shape(start={"type": "Alert", "name": ALERT}, types=["Alert", "Pod"],
               steps=[{"edge_type": "FIRING_ON", "join_rule": None,
                       "produced_by": [["kubernetes", "pods_list"]]}]),
    ])
    with (run / "routes.jsonl").open("a") as handle:
        handle.write("not json\n")
        handle.write(json.dumps({"schema_version": 99, "record": "route_shape"}) + "\n")
        handle.write("[]\n")
        smuggled = _shape(pod_name=POD_NAME, recorded_at="2026-11-18T10:00:00Z")
        handle.write(json.dumps(smuggled) + "\n")
    shapes, notes = read_run_routes(run)
    # The smuggled record validates (unknown keys are dropped at read time)
    # and its planted data never survives the whitelist.
    assert len(shapes) == 3
    assert all(POD_NAME not in json.dumps(s) for s in shapes)
    assert any("corrupt" in note for note in notes)
    index = RoutesIndex.load(tmp_path)
    assert len(index.groups) == 2
    assert any("corrupt" in note and "c" * 32 in note for note in index.notes)


def test_index_tolerates_missing_and_unreadable_files(tmp_path):
    (tmp_path / ("d" * 32)).mkdir()
    index = RoutesIndex.load(tmp_path)
    assert index.groups == {} and index.notes == []
    assert RoutesIndex.load(tmp_path / "missing").groups == {}


# -- past_routes output ----------------------------------------------------


def test_past_routes_returns_top_routes_with_counts_and_reminder(tmp_path):
    shapes = []
    for number in range(7):
        steps = json.loads(json.dumps(_shape()["steps"]))
        steps[0]["produced_by"] = [["kubernetes", f"tool_{number}"]]
        shapes.append(_shape(steps=steps, recorded_at=f"2026-11-{10 + number:02d}T10:00:00Z"))
    _write_run(tmp_path, "a" * 32, shapes + [
        _shape(start={"type": "Alert", "name": "OtherAlert"}),
        _shape(start={"type": "Pod"}, types=["Pod", "ImageTag"],
               steps=[{"edge_type": "RUNS_IMAGE", "join_rule": "Pod.image -> ImageTag.tag",
                       "produced_by": [["kubernetes", "pods_list"]]}]),
    ])
    index = RoutesIndex.load(tmp_path)
    past = PastRoutesTool(index)
    result = past("Alert", ALERT)
    assert result["start"] == {"type": "Alert", "name": ALERT}
    assert len(result["routes"]) == 5
    first = result["routes"][0]
    assert first["seen"] == 1 and first["last_seen"] == "2026-11-16T10:00:00Z"
    assert first["types"] == ["Alert", "Pod", "ImageTag", "Commit"]
    assert first["steps"][0]["produced_by"] == [["kubernetes", "tool_6"]]
    assert "found" in first and "partial" in first
    assert len(result["other_routes_seen"]) == 2
    assert result["other_route_count"] == 2
    assert all("seen" in other and "types" in other for other in result["other_routes_seen"])
    assert "not causes" in result["reminder"] and "re-read" in result["reminder"]
    # Without an alert name every Alert route is a candidate; other starts are not.
    assert len(past("Alert")["routes"]) == 5
    assert past("Alert")["other_route_count"] == 3
    assert past("Pod")["routes"][0]["types"] == ["Pod", "ImageTag"]
    assert past("ImageTag")["routes"] == []
    empty = past("Commit")
    assert empty["routes"] == [] and empty["reminder"] == REMINDER


def test_past_routes_input_validation_never_echoes_values(tmp_path):
    past = PastRoutesTool(RoutesIndex.load(tmp_path))
    for kwargs in ({"start_type": ""}, {"start_type": 5}, {"start_type": "A`|`B"},
                   {"start_type": "Alert", "alert_name": ""}, {"start_type": "Alert", "alert_name": TOKEN * 20}):
        with pytest.raises(PastRoutesError) as error:
            past(**kwargs)
        assert TOKEN not in str(error.value)
    # A long-but-valid alert name is accepted verbatim as a filter.
    assert past("Alert", TOKEN)["routes"] == []


def test_past_routes_registered_on_the_proxy(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            result = await client.call_tool(
                "past_routes", {"start_type": "Alert", "alert_name": ALERT}
            )
            return result.structured_content

    try:
        content = asyncio.run(scenario())
    finally:
        runtime.close()
    assert content["routes"] == []
    assert content["reminder"] == REMINDER


# -- graph_path suggestion -------------------------------------------------


def test_graph_path_suggestion_only_when_a_match_exists(tmp_path):
    _write_run(tmp_path, "e" * 32, [_shape()])
    matching = RoutesIndex.load(tmp_path)

    def answer(routes):
        runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
        try:
            tool = GraphPathTool(runtime.graph, runtime.mapper, runtime.ledger,
                                 routes=routes)
            return tool(start=f"Alert:{ALERT}/none/none", end_type="PullRequest")
        finally:
            runtime.close()

    found = answer(matching)
    suggested = [h for h in found["hints"] if "past_route" in h]
    assert len(suggested) == 1
    hint = suggested[0]
    assert hint["suggestion"] is True and "suggestion" in hint["hint"]
    assert hint["hint"].startswith("suggestion from past routes, not a cause")
    assert hint["past_route"]["next_type"] == "Pod"
    assert hint["past_route"]["produced_by"] == [["kubernetes", "pods_list"]]
    assert hint["past_route"]["seen"] == 1
    assert hint["past_route"]["last_seen"] == "2026-11-18T10:00:00Z"

    _write_run(tmp_path / "mismatch", "f" * 32,
               [_shape(start={"type": "Alert", "name": "OtherAlert"})])
    mismatched = answer(RoutesIndex.load(tmp_path / "mismatch"))
    assert all("past_route" not in h for h in mismatched["hints"])
    none = answer(None)
    assert all("past_route" not in h for h in none["hints"])


def test_past_suggestion_for_a_dangling_hint_names_the_missing_type(tmp_path):
    _write_run(tmp_path, "e" * 32, [_shape()])
    index = RoutesIndex.load(tmp_path)
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        tool = GraphPathTool(runtime.graph, runtime.mapper, runtime.ledger, routes=index)
        dangling = tool._past_suggestion("Alert", f"{ALERT}/x/y", "ImageTag")
        assert dangling["past_route"]["next_type"] == "ImageTag"
        assert dangling["past_route"]["produced_by"] == [["kubernetes", "pods_get"]]
        # A missing type the past route never fetched gets no suggestion.
        assert tool._past_suggestion("Alert", f"{ALERT}/x/y", "Volume") is None
        # No matching route (other alert) suggests nothing.
        assert tool._past_suggestion("Alert", "NoMatch/x/y") is None
    finally:
        runtime.close()


# -- review fixes (red-first probes from REVIEW.md) ------------------------


def test_partial_route_shape_survives_many_dangling_hints(tmp_path):
    # REVIEW.md blocker 1: two ordinary replica pods yield more than
    # MAX_HINTS dangling hints; the route must still be stored.
    from karto.routes import MAX_HINTS

    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        for n in range(2):
            runtime.mapper.map_call(
                "kubernetes", "pods_get",
                {"metadata": {"namespace": "shop", "name": f"pod-{n}"},
                 "spec": {"containers": [{"image": "demo:" + "a" * 40}]}},
                call_id=f"c{n}", called_at="2026-11-18T10:00:00Z",
            )
        answer = runtime.graph_path("Pod:shop/pod-0", end_type="Commit")
        assert answer["partial"]
        assert len(answer["hints"]) > MAX_HINTS  # the loss scenario
    finally:
        runtime.close()
    lines = (runtime.ledger.directory / "routes.jsonl").read_text().splitlines()
    assert len(lines) == 1
    shape = json.loads(lines[0])
    assert shape["outcome"] == "partial"
    assert shape["types"][0] == "Pod"
    assert 0 < len(shape["hints"]) <= MAX_HINTS
    assert "pod-0" not in lines[0] and "shop/" not in lines[0]


def test_graph_path_suggestion_evaluates_every_hint(tmp_path):
    # REVIEW.md blocker 2: an unrelated first dangling hint (Flow) must not
    # suppress the matching suggestion for a later hint (Commit).
    _write_run(tmp_path / "past", "e" * 32, [_shape()])
    index = RoutesIndex.load(tmp_path / "past")
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        runtime.mapper.map_call(
            "grafana", "alerting_rules_read",
            {"uid": "rule1", "alerts": [{"labels": {"alertname": ALERT,
             "namespace": "shop", "pod": "pod-0"}, "state": "firing"}]},
            call_id="alert", called_at="2026-11-18T10:00:00Z",
        )
        runtime.mapper.map_call(
            "kubernetes", "pods_get",
            {"metadata": {"namespace": "shop", "name": "pod-0"},
             "spec": {"containers": [{"image": "demo:" + "a" * 40}]}},
            call_id="pod", called_at="2026-11-18T10:00:00Z",
        )
        tool = GraphPathTool(runtime.graph, runtime.mapper, runtime.ledger, routes=index)
        answer = tool(f"Alert:{ALERT}/shop/pod-0", end_type="Commit")
    finally:
        runtime.close()
    hints = answer["hints"]
    # Unrelated hints come first (LokiLog reverse-side, then Flow); the
    # matching Commit suggestion must not be suppressed by either.
    assert hints[0]["type"] in ("LokiLog", "Flow")
    assert any(h.get("type") == "Flow" for h in hints)
    assert any(h.get("type") == "Commit" for h in hints)
    suggested = [h for h in hints if "past_route" in h]
    assert len(suggested) == 1
    assert suggested[0]["past_route"]["next_type"] == "Commit"
    assert suggested[0]["past_route"]["produced_by"] == [["github", "list_commits"]]


def test_index_rejects_internally_impossible_shapes(tmp_path):
    # REVIEW.md blocker 3: type sequence and step list must agree with the
    # start, and a name is only meaningful for an Alert start.
    broken = [
        # newest: would win the top slot and suggest a false "next Commit"
        _shape(types=["Pod", "Commit"], recorded_at="2026-11-19T10:00:00Z"),
        _shape(start={"type": "Pod", "name": "x"}, types=["Pod", "ImageTag"],
               steps=_shape()["steps"][:1], recorded_at="2026-11-17T10:00:00Z"),
        _shape(steps=_shape()["steps"][:2], recorded_at="2026-11-17T10:00:00Z"),
    ]
    run = _write_run(tmp_path, "a" * 32, [_shape()] + broken)
    shapes, notes = read_run_routes(run)
    assert len(shapes) == 1
    assert any("corrupt" in note for note in notes)
    index = RoutesIndex.load(tmp_path)
    assert len(index.groups) == 1
    assert any("corrupt" in note and "a" * 32 in note for note in index.notes)
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    try:
        tool = GraphPathTool(runtime.graph, runtime.mapper, runtime.ledger, routes=index)
        suggestion = tool._past_suggestion("Alert", f"{ALERT}/x/y")
    finally:
        runtime.close()
    assert suggestion["past_route"]["next_type"] == "Pod"  # from the valid record


def test_corrupt_utf8_line_keeps_valid_lines(tmp_path):
    # REVIEW.md follow-up 4: encoding damage on one line must not discard
    # the run's other records.
    run = tmp_path / ("b" * 32)
    run.mkdir()
    line = json.dumps(_shape(), sort_keys=True).encode()
    other = json.dumps(_shape(start={"type": "Alert", "name": "Other"}),
                       sort_keys=True).encode()
    (run / "routes.jsonl").write_bytes(line + b"\n\xff\n" + other + b"\n")
    shapes, notes = read_run_routes(run)
    assert len(shapes) == 2
    assert any("corrupt" in note for note in notes)
    assert len(RoutesIndex.load(tmp_path).groups) == 2
