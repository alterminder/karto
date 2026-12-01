"""Argo CD and Kargo in the graph: the 17 Nov 2026 live capture mapped end to
end through the real kubernetes.yaml variants (``when`` on kind/apiVersion).

Evidence only: Freight, Stage and Application extend the incident path with
deploy state. Nothing here follows Application.sync_revision (a homelab
commit) into the homelab repository, and fix_scope never offers these types
as fix candidates. The mcgp-demo Pod record is built inline: the capture holds
no Pod, and the Application's sync result names the image its deployment runs
(the same 40-hex tag the freight carries).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from karto.graph import SessionGraph
from karto.graph_tools import GraphPathTool
from karto.mapper import Mapper, load_mappings, parse_payload
from karto.redact import redact

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures" / "kubernetes"
MAPPINGS = load_mappings(ROOT / "mappings")
CALL_TIME = "2026-11-17T12:00:00Z"

TAG = "7caff362ef85cdb36b5978019f4d779474dd7dda"
FREIGHT = "mcgp/704a163bf8688c157b396993ac5ed673cd56d539"  # ignorant-raccoon
FREIGHT_OLD = "mcgp/1489b7dea789777f60156fb1c68f5b8fd80b17bb"  # angry-worm
STAGE = "mcgp/checkout"
APP = "argocd/mcgp-demo"
POD_KEY = "mcgp-demo/checkout-6d7f8"

POD = {
    "apiVersion": "v1",
    "kind": "Pod",
    "metadata": {
        "name": "checkout-6d7f8",
        "namespace": "mcgp-demo",
        "uid": "b1a4c3d2-0000-4000-8000-000000000001",
    },
    "spec": {"containers": [{"image": f"registry.alter.lab/mcgp-demo/checkout:{TAG}"}]},
    "status": {"startTime": "2026-11-17T10:12:00Z"},
}

LIST_FIXTURES = [
    "resources_list_stages.json",
    "resources_list_freights.json",
    "resources_list_promotions.json",
]


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _structured(name):
    return _fixture(name)["structuredContent"]


def _text_payload(name):
    return parse_payload(_fixture(name)["content"][0]["text"])


def _map_all(mapper):
    """One session: the mcgp-demo Pod plus the four captured resources_* calls
    (resources_get maps structuredContent, resources_list the text envelope)."""
    calls = [
        ("pods_get", redact(copy.deepcopy(POD)), "pod-1"),
        (
            "resources_get",
            redact(copy.deepcopy(_structured("resources_get_application.json"))),
            "app-1",
        ),
    ]
    calls += [
        ("resources_list", redact(_text_payload(name)), f"list-{i}")
        for i, name in enumerate(LIST_FIXTURES)
    ]
    return [
        mapper.map_call("kubernetes", tool, payload, call_id=call_id, called_at=CALL_TIME)
        for tool, payload, call_id in calls
    ]


def _pairs(graph, query):
    rows = graph.db.execute(query).fetchall()
    return {(row["a"], row["b"]) for row in rows}


def test_fixture_envelopes_carry_the_full_objects():
    # The mapping choice is pinned: resources_get maps structuredContent and
    # resources_list the text envelope; both hold the full objects here (the
    # compact-row list envelope of pods_list does not appear in these tools).
    assert _structured("resources_get_application.json") == _text_payload(
        "resources_get_application.json"
    )
    for name in LIST_FIXTURES:
        assert _structured(name)["items"] == _text_payload(name)


def test_the_four_fixtures_map_into_the_graph():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        results = _map_all(mapper)

        assert graph.node_keys("Application") == [APP]
        assert graph.node_keys("Stage") == [STAGE]
        assert sorted(graph.node_keys("Freight")) == [FREIGHT_OLD, FREIGHT]
        image = f"registry.alter.lab/mcgp-demo/checkout:{TAG}"
        assert graph.node_keys("ImageTag") == [image]

        # Freight --PROMOTES_IMAGE--> ImageTag (join on repository and tag).
        rows = graph.db.execute(
            "MATCH (f:Freight)-[r:PROMOTES_IMAGE]->(i:ImageTag) "
            "RETURN f.key AS f, i.key AS i, r.join_value AS v"
        ).fetchall()
        assert {(r["f"], r["i"], r["v"]) for r in rows} == {
            (FREIGHT, image, f"registry.alter.lab/mcgp-demo/checkout/{TAG}")
        }

        # Stage --HAS_FREIGHT--> Freight: the current freight from Stage
        # status only; the Promotion attempts in the capture (one Failed,
        # one Succeeded) never add evidence.
        assert _pairs(
            graph,
            "MATCH (s:Stage)-[:HAS_FREIGHT]->(f:Freight) "
            "RETURN s.key AS a, f.key AS b",
        ) == {(STAGE, FREIGHT)}

        # Application --DEPLOYS--> Pod through the destination namespace.
        assert _pairs(
            graph,
            "MATCH (a:Application)-[:DEPLOYS]->(p:Pod) "
            "RETURN a.key AS a, p.key AS b",
        ) == {(APP, POD_KEY)}

        # Stage --AUTHORIZED_FOR--> Application via the authorized-stage
        # annotation (namespace:stage).
        assert _pairs(
            graph,
            "MATCH (s:Stage)-[:AUTHORIZED_FOR]->(a:Application) "
            "RETURN s.key AS a, a.key AS b",
        ) == {(STAGE, APP)}

        app = graph.db.execute(
            "MATCH (n:Application {key: $key}) RETURN properties(n) AS props",
            {"key": APP},
        ).fetchall()[0]["props"]
        assert app["destination_namespace"] == "mcgp-demo"
        assert app["sync_status"] == "Synced"
        assert app["sync_revision"] == "b291db73e00a2d3d87993faf0a899d1f254ae390"
        assert app["health"] == "Progressing"
        assert app["authorized_stage"] == "mcgp:checkout"

        # Every call writes provenance except the Promotion attempt list:
        # no variant matches those records, so it maps nothing at all.
        assert all(r.tool_call_written for r in results[:4])
        assert not results[4].tool_call_written
        assert sum(r.skipped_secrets for r in results) == 0


def test_promotion_attempts_never_become_current_freight_evidence():
    # Phase and order must not matter: Failed, Running and older Succeeded
    # Promotion attempts neither overwrite the status-derived Stage freight
    # nor create HAS_FREIGHT edges, before or after the Stage record.
    attempts = _text_payload("resources_list_promotions.json")
    running = copy.deepcopy(attempts[0])
    running["status"]["phase"] = "Running"
    attempts = [running, *reversed(attempts)]
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        for call_id, payload in [
            ("p-before", attempts),
            ("stages", _text_payload("resources_list_stages.json")),
            ("p-after", list(reversed(attempts))),
            ("freights", _text_payload("resources_list_freights.json")),
        ]:
            mapper.map_call(
                "kubernetes",
                "resources_list",
                redact(copy.deepcopy(payload)),
                call_id=call_id,
                called_at=CALL_TIME,
            )
        stage = graph.db.execute(
            "MATCH (n:Stage {key: $key}) RETURN properties(n) AS props",
            {"key": STAGE},
        ).fetchall()[0]["props"]
        assert stage["freight"] == FREIGHT.split("/", 1)[1]
        assert _pairs(
            graph,
            "MATCH (s:Stage)-[:HAS_FREIGHT]->(f:Freight) "
            "RETURN s.key AS a, f.key AS b",
        ) == {(STAGE, FREIGHT)}


def test_application_get_and_list_map_the_same_evidence():
    # resources_list must map the Application with the same fields as
    # resources_get (source: text, each: "$[*]"), or an agent using the
    # advertised list tool never gets the DEPLOYS/AUTHORIZED_FOR half.
    app = _structured("resources_get_application.json")
    snapshots = []
    for via, payload in [
        ("resources_get", copy.deepcopy(app)),
        ("resources_list", parse_payload(json.dumps([copy.deepcopy(app)]))),
    ]:
        with SessionGraph() as graph:
            mapper = Mapper(graph, MAPPINGS)
            result = mapper.map_call(
                "kubernetes", via, redact(payload), call_id="app", called_at=CALL_TIME
            )
            assert result.tool_call_written
            mapper.map_call(
                "kubernetes",
                "pods_get",
                redact(copy.deepcopy(POD)),
                call_id="pod",
                called_at=CALL_TIME,
            )
            mapper.map_call(
                "kubernetes",
                "resources_list",
                redact(_text_payload("resources_list_stages.json")),
                call_id="stages",
                called_at=CALL_TIME,
            )
            rows = graph.db.execute(
                "MATCH (n:Application) RETURN properties(n) AS props"
            ).fetchall()
            assert len(rows) == 1, f"{via} mapped no Application"
            snapshots.append(
                (
                    rows[0]["props"],
                    _pairs(
                        graph,
                        "MATCH (a:Application)-[:DEPLOYS]->(p:Pod) "
                        "RETURN a.key AS a, p.key AS b",
                    ),
                    _pairs(
                        graph,
                        "MATCH (s:Stage)-[:AUTHORIZED_FOR]->(a:Application) "
                        "RETURN s.key AS a, a.key AS b",
                    ),
                )
            )
    assert snapshots[0] == snapshots[1]
    props, deploys, authorized = snapshots[0]
    assert props["destination_namespace"] == "mcgp-demo"
    assert props["authorized_stage"] == "mcgp:checkout"
    assert deploys == {(APP, POD_KEY)}
    assert authorized == {(STAGE, APP)}


def test_stage_freight_is_the_current_summary_not_the_last_attempt():
    # lastPromotion is the last completed attempt (including Failed); the
    # deployed freight is status.freightSummary (derived from the current
    # freightHistory entry). A Failed attempt, a Failed attempt followed by
    # a Running one, and a first-ever failure with no history must never
    # become deployed evidence — through resources_get or resources_list.
    base = _text_payload("resources_list_stages.json")[0]
    failed = copy.deepcopy(base["status"]["lastPromotion"])
    failed["name"] = "checkout.failed-attempt.1489b7d"
    failed["freight"]["name"] = FREIGHT_OLD.split("/", 1)[1]
    failed["status"]["phase"] = "Failed"
    running = copy.deepcopy(failed)
    running["name"] = "checkout.running-attempt"
    running["status"]["phase"] = "Running"

    def failed_last(status):
        status["lastPromotion"] = copy.deepcopy(failed)

    def failed_then_running(status):
        status["lastPromotion"] = copy.deepcopy(failed)
        status["currentPromotion"] = copy.deepcopy(running)

    def first_ever_failure(status):
        status["lastPromotion"] = copy.deepcopy(failed)
        status["freightHistory"] = []
        status["freightSummary"] = "0/1 Fulfilled"

    for scenario in (failed_last, failed_then_running, first_ever_failure):
        for via in ("resources_get", "resources_list"):
            record = copy.deepcopy(base)
            scenario(record["status"])
            payload = record if via == "resources_get" else [record]
            with SessionGraph() as graph:
                mapper = Mapper(graph, MAPPINGS)
                mapper.map_call(
                    "kubernetes",
                    "resources_list",
                    redact(
                        copy.deepcopy(_text_payload("resources_list_freights.json"))
                    ),
                    call_id="freights",
                    called_at=CALL_TIME,
                )
                result = mapper.map_call(
                    "kubernetes",
                    via,
                    redact(copy.deepcopy(payload)),
                    call_id="stage",
                    called_at=CALL_TIME,
                )
                assert result.tool_call_written
                where = f"{scenario.__name__}/{via}"
                stage_props = graph.db.execute(
                    "MATCH (n:Stage {key: $key}) RETURN properties(n) AS props",
                    {"key": STAGE},
                ).fetchall()[0]["props"]
                pairs = _pairs(
                    graph,
                    "MATCH (s:Stage)-[:HAS_FREIGHT]->(f:Freight) "
                    "RETURN s.key AS a, f.key AS b",
                )
                if scenario is first_ever_failure:
                    assert pairs == set(), f"{where}: {pairs}"
                else:
                    assert stage_props["freight"] == FREIGHT.split("/", 1)[1], where
                    assert pairs == {(STAGE, FREIGHT)}, f"{where}: {pairs}"


def test_graph_path_from_the_mcgp_demo_pod_through_imagetag():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        _map_all(mapper)
        tool = GraphPathTool(graph, mapper)

        # From the pod through ImageTag: to the freight (the pod's image tag
        # is the freight's tag), and on to the stage.
        answer = tool(start=f"Pod:{POD_KEY}", end=f"Freight:{FREIGHT}")
        assert [n["type"] for n in answer["nodes"]] == ["Pod", "ImageTag", "Freight"]
        assert [e["type"] for e in answer["edges"]] == [
            "RUNS_IMAGE",
            "PROMOTES_IMAGE",
        ]
        answer = tool(start=f"ImageTag:registry.alter.lab/mcgp-demo/checkout:{TAG}", end=f"Stage:{STAGE}")
        assert [n["type"] for n in answer["nodes"]] == [
            "ImageTag", "Freight", "Stage",
        ]
        assert [e["type"] for e in answer["edges"]] == [
            "PROMOTES_IMAGE",
            "HAS_FREIGHT",
        ]
        answer = tool(start=f"Stage:{STAGE}", end=f"Application:{APP}")
        assert [n["type"] for n in answer["nodes"]] == ["Stage", "Application"]
        assert [e["type"] for e in answer["edges"]] == ["AUTHORIZED_FOR"]
        # The Application reaches the pod directly (DEPLOYS, destination
        # namespace). That shortcut is why the shortest Pod -> Stage route is
        # two hops through the Application, not the freight chain; the chain
        # itself is the edge set asserted in the mapping test.
        answer = tool(start=f"Pod:{POD_KEY}", end=f"Application:{APP}")
        assert answer["found"]
        assert [e["type"] for e in answer["edges"]] == ["DEPLOYS"]
        answer = tool(start=f"Pod:{POD_KEY}", end=f"Stage:{STAGE}")
        assert [e["type"] for e in answer["edges"]] == [
            "DEPLOYS",
            "AUTHORIZED_FOR",
        ]


def test_a_kind_without_a_variant_maps_nothing():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        result = mapper.map_call(
            "kubernetes",
            "resources_list",
            redact([{"apiVersion": "kargo.akuity.io/v1alpha1", "kind": "Warehouse"}]),
            call_id="w1",
            called_at=CALL_TIME,
        )
        assert result.nodes == []
        assert not result.tool_call_written
        assert graph.db.execute("MATCH (n) RETURN count(n) AS n").fetchall()[0]["n"] == 0


def test_secret_is_still_refused_for_the_new_kinds():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        secret = redact(parse_payload(_fixture("secret_get.json")["content"][0]["text"]))
        result = mapper.map_call(
            "kubernetes", "resources_get", secret, call_id="s1", called_at=CALL_TIME
        )
        assert result.skipped_secrets == 1
        assert not result.tool_call_written

        # A Secret among real records is dropped before ``each`` applies.
        result = mapper.map_call(
            "kubernetes",
            "resources_list",
            redact([secret, _text_payload("resources_list_stages.json")[0]]),
            call_id="s2",
            called_at=CALL_TIME,
        )
        assert result.skipped_secrets == 1
        assert graph.node_keys("Stage") == [STAGE]
        assert graph.node_keys("Pod") == []


def test_even_a_secret_variant_maps_nothing(tmp_path):
    # The Secret ban is hard-coded and beats any mapping: a ``when`` that
    # matches kind Secret cannot map one.
    (tmp_path / "kubernetes.yaml").write_text(
        """
server: kubernetes
tools:
  resources_get:
    when:
      kind: Secret
    each: "$"
    node: Pod
    key: metadata.name
    props:
      name: metadata.name
""".strip()
        + "\n",
        encoding="utf-8",
    )
    graph = SessionGraph()
    try:
        mapper = Mapper(graph, load_mappings(tmp_path))
        secret = redact(parse_payload(_fixture("secret_get.json")["content"][0]["text"]))
        result = mapper.map_call(
            "kubernetes", "resources_get", secret, call_id="s1", called_at=CALL_TIME
        )
        assert result.skipped_secrets == 1
        assert graph.db.execute("MATCH (n) RETURN count(n) AS n").fetchall()[0]["n"] == 0
    finally:
        graph.close()


def test_redaction_still_applies_to_the_new_payloads():
    payload = copy.deepcopy(_structured("resources_get_application.json"))
    payload["metadata"]["annotations"]["kargo.akuity.io/authorized-stage"] = (
        "karto:checkout ghp_1234567890abcdef1234567890abcdef12345678"
    )
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        mapper.map_call(
            "kubernetes",
            "resources_get",
            redact(payload),
            call_id="r1",
            called_at=CALL_TIME,
        )
        mapper.map_call(
            "kubernetes",
            "resources_list",
            redact(_text_payload("resources_list_stages.json")),
            call_id="r2",
            called_at=CALL_TIME,
        )
        rows = graph.db.execute(
            "MATCH (n) RETURN labels(n)[0] AS label, properties(n) AS props"
        ).fetchall()
        dumped = json.dumps([dict(row) for row in rows])
        # redact() drops the secret-looking dict field before the mapper sees
        # it: the token is nowhere in the graph...
        assert "ghp_" not in dumped
        app = next(row for row in rows if row["label"] == "Application")
        assert "authorized_stage" not in app["props"]
        # ...and the contaminated value cannot become a join value, so the
        # Stage -> Application link stays unwritten (it fires when clean).
        assert graph.node_keys("Stage") == [STAGE]
        assert _pairs(
            graph,
            "MATCH (s:Stage)-[:AUTHORIZED_FOR]->(a:Application) "
            "RETURN s.key AS a, a.key AS b",
        ) == set()


def test_freight_links_only_to_its_own_repository_image():
    """A Freight promotes one image: an unrelated repository that happens to
    use the same tag must not join to it."""
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS)
        _map_all(mapper)
        other = copy.deepcopy(POD)
        other["metadata"].update(name="redis-0", uid="b1a4c3d2-0000-4000-8000-000000000002")
        other["spec"]["containers"][0]["image"] = f"redis:{TAG}"
        mapper.map_call("kubernetes", "pods_get", redact(other), call_id="pod-2",
                        called_at=CALL_TIME)
        assert _pairs(
            graph,
            "MATCH (f:Freight)-[:PROMOTES_IMAGE]->(i:ImageTag) RETURN f.key AS a, i.key AS b",
        ) == {(FREIGHT, f"registry.alter.lab/mcgp-demo/checkout:{TAG}")}
