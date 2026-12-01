import copy
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from karto import mapper as mapper_module
from karto.action_targets import derive
from karto.graph import SessionGraph
from karto.mapper import (
    Mapper,
    MappingSet,
    _pr_number,
    load_mappings,
    parse_payload,
)
from karto.redact import REDACTED, redact

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
MAPPINGS_DIR = ROOT / "mappings"
MAPPINGS = load_mappings(MAPPINGS_DIR)

SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
STAGING_SHA = "D7251A3710932F0D375B4A5628D0A9D9572FD6B0"
CALL_TIME = "2026-11-15T12:00:00Z"
# Repository-qualified identity (config-lineage design): Commit keys are
# "owner/repo@sha" and PullRequest keys "owner/repo#number"; the owner/repo
# comes from the call's owner/repo arguments.
REPO = "demo/shop"
GITHUB_ARGS = {"owner": "demo", "repo": "shop"}


def commit_key(sha):
    return f"{REPO}@{sha}"


def pr_key(number):
    return f"{REPO}#{number}"


IMAGE_RULE = "ImageTag.tag -> Commit.sha"
REVISION_RULE = "ImageDigest.revision_label -> Commit.sha"
ALERT_RULE = "Alert.namespace+pod -> Pod.namespace+name"
EVENT_RULE = "Event.namespace+object_name -> Pod.namespace+name"
PR_RULE = "Commit.repo+pr_number -> PullRequest.repo+number"
FREIGHT_TAG_RULE = "Freight.image_repo+tag -> ImageTag.repository+tag"
DEPLOYS_RULE = "Application.destination_namespace -> Pod.namespace"

MAPPING_FILES = {
    "github": "github.yaml",
    "kubernetes": "kubernetes.yaml",
    "grafana": "grafana.yaml",
}


def fixture_payload(relative):
    data = json.loads((FIXTURES / relative).read_text(encoding="utf-8"))
    return parse_payload(data["content"][0]["text"])


def fixture_text(relative):
    data = json.loads((FIXTURES / relative).read_text(encoding="utf-8"))
    return data["content"][0]["text"]


def fixture_structured(relative):
    data = json.loads((FIXTURES / relative).read_text(encoding="utf-8"))
    return data["structuredContent"]


@pytest.fixture
def make_mapper():
    graphs = []

    def factory(node_cap=500):
        graph = SessionGraph()
        graphs.append(graph)
        return graph, Mapper(graph, MAPPINGS, node_cap=node_cap)

    yield factory
    for graph in graphs:
        graph.close()


def map_fixture(
    mapper,
    relative,
    server,
    tool,
    *,
    call_id="call-1",
    payload=None,
    args=None,
):
    value = fixture_payload(relative) if payload is None else payload
    return mapper.map_call(
        server,
        tool,
        redact(value),
        call_id=call_id,
        called_at=CALL_TIME,
        args=GITHUB_ARGS if (args is None and server == "github") else args,
    )


def counts(graph):
    nodes = graph.db.execute("MATCH (n) RETURN count(n) AS n").fetchall()[0]["n"]
    edges = graph.db.execute("MATCH ()-[r]->() RETURN count(r) AS n").fetchall()[0]["n"]
    return nodes, edges


def type_counts(graph):
    rows = graph.db.execute(
        "MATCH (n) RETURN labels(n)[0] AS label, count(n) AS n"
    ).fetchall()
    return {row["label"]: row["n"] for row in rows}


def node_props(graph, label, key):
    rows = graph.db.execute(
        f"MATCH (n:`{label}` {{key: $key}}) RETURN properties(n) AS props",
        {"key": key},
    ).fetchall()
    return rows[0]["props"] if rows else None


def edge_props(graph, rel_type, from_label, from_key, to_label, to_key):
    rows = graph.db.execute(
        f"""
        MATCH (a:`{from_label}` {{key: $from_key}})
              -[r:`{rel_type}`]->
              (b:`{to_label}` {{key: $to_key}})
        RETURN r.call_ids AS call_ids, r.join_key AS join_key,
               r.join_value AS join_value
        """,
        {"from_key": from_key, "to_key": to_key},
    ).fetchall()
    return rows[0] if rows else None


# Per-fixture counts. Dangling includes BOTH sides of every join: a Commit with
# no ImageTag and a Pod with no Alert are recorded just like the forward side.
CASES = [
    (
        "github/list_pull_requests.json",
        "github",
        "list_pull_requests",
        6,
        5,
        {"PullRequest": 5, "ToolCall": 1},
        {PR_RULE: 5},
    ),
    (
        "github/pull_request_read_42.json",
        "github",
        "pull_request_read",
        2,
        1,
        {"PullRequest": 1, "ToolCall": 1},
        {PR_RULE: 1},
    ),
    (
        "github/get_commit.json",
        "github",
        "get_commit",
        2,
        1,
        {"Commit": 1, "ToolCall": 1},
        {PR_RULE: 1, IMAGE_RULE: 1, REVISION_RULE: 1},
    ),
    (
        "github/list_commits.json",
        "github",
        "list_commits",
        6,
        5,
        {"Commit": 5, "ToolCall": 1},
        {PR_RULE: 5, IMAGE_RULE: 5, REVISION_RULE: 5},
    ),
    (
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        12,
        17,
        {"Pod": 6, "ImageTag": 5, "ToolCall": 1},
        {IMAGE_RULE: 5, ALERT_RULE: 6, EVENT_RULE: 6, FREIGHT_TAG_RULE: 5, DEPLOYS_RULE: 6,
         "ImageTag.repository+tag -> ImageDigest.repository+tag": 5,
         "Flow.src_namespace+src_pod -> Pod.namespace+name": 6,
         "Flow.dst_namespace+dst_pod -> Pod.namespace+name": 6,
         "Metric.namespace+pod -> Pod.namespace+name": 6,
         "PVC.namespace+pod_names[*] -> Pod.namespace+name": 6,
         "PodLog.namespace+pod -> Pod.namespace+name": 6,
         "LokiLog.namespace+pod -> Pod.namespace+name": 6},
    ),
    (
        "kubernetes/pods_list_in_namespace.json",
        "kubernetes",
        "pods_list_in_namespace",
        9,
        12,
        {"Pod": 4, "ImageTag": 4, "ToolCall": 1},
        {IMAGE_RULE: 4, ALERT_RULE: 4, EVENT_RULE: 4, FREIGHT_TAG_RULE: 4, DEPLOYS_RULE: 4,
         "ImageTag.repository+tag -> ImageDigest.repository+tag": 4,
         "Flow.src_namespace+src_pod -> Pod.namespace+name": 4,
         "Flow.dst_namespace+dst_pod -> Pod.namespace+name": 4,
         "Metric.namespace+pod -> Pod.namespace+name": 4,
         "PVC.namespace+pod_names[*] -> Pod.namespace+name": 4,
         "PodLog.namespace+pod -> Pod.namespace+name": 4,
         "LokiLog.namespace+pod -> Pod.namespace+name": 4},
    ),
    (
        "kubernetes/pods_get.json",
        "kubernetes",
        "pods_get",
        3,
        3,
        {"Pod": 1, "ImageTag": 1, "ToolCall": 1},
        {IMAGE_RULE: 1, ALERT_RULE: 1, EVENT_RULE: 1, FREIGHT_TAG_RULE: 1, DEPLOYS_RULE: 1,
         "ImageTag.repository+tag -> ImageDigest.repository+tag": 1,
         "Flow.src_namespace+src_pod -> Pod.namespace+name": 1,
         "Flow.dst_namespace+dst_pod -> Pod.namespace+name": 1,
         "Metric.namespace+pod -> Pod.namespace+name": 1,
         "PVC.namespace+pod_names[*] -> Pod.namespace+name": 1,
         "PodLog.namespace+pod -> Pod.namespace+name": 1,
         "LokiLog.namespace+pod -> Pod.namespace+name": 1},
    ),
    (
        "grafana/alerting_rules_read_checkout.json",
        "grafana",
        "alerting_rules_read",
        2,
        1,
        {"Alert": 1, "ToolCall": 1},
        {ALERT_RULE: 1},
    ),
    (
        "grafana/alerting_rules_read_unrelated.json",
        "grafana",
        "alerting_rules_read",
        2,
        1,
        {"Alert": 1, "ToolCall": 1},
        {ALERT_RULE: 1},
    ),    # operation=list returns rule summaries with no alert instances: the call
    # is recorded, but no Alert is mapped (the agent reads the rule with get).
    (
        "grafana/alerting_rules_read_list.json",
        "grafana",
        "alerting_rules_read",
        1,
        0,
        {"ToolCall": 1},
        {},
    ),
]


@pytest.mark.parametrize(
    "relative,server,tool,nodes,edges,expected_types,expected_dangling",
    CASES,
)
def test_mapping_counts_for_each_fixture(
    make_mapper,
    relative,
    server,
    tool,
    nodes,
    edges,
    expected_types,
    expected_dangling,
):
    graph, mapper = make_mapper()
    result = map_fixture(mapper, relative, server, tool, call_id="c1")

    assert counts(graph) == (nodes, edges)
    assert type_counts(graph) == expected_types
    assert result.tool_call_written
    assert result.skipped_secrets == 0

    stats = mapper.join_stats()
    for rule, expected in expected_dangling.items():
        assert stats[rule] == {"matched": 0, "dangling": expected}
    for rule, stat in stats.items():
        if rule not in expected_dangling:
            assert stat == {"matched": 0, "dangling": 0}

    tool_calls = graph.db.execute(
        "MATCH (t:ToolCall) RETURN properties(t) AS props"
    ).fetchall()
    assert len(tool_calls) == 1
    props = tool_calls[0]["props"]
    assert props["src_server"] == server
    assert props["src_tool"] == tool
    assert props["call_id"] == "c1"
    assert props["called_at"] == CALL_TIME
    expected_rev = hashlib.sha256(
        (MAPPINGS_DIR / MAPPING_FILES[server]).read_bytes()
    ).hexdigest()[:12]
    assert props["mapping_rev"] == expected_rev
    assert len(props["mapping_rev"]) == 12


def test_pr_detail_maps_only_a_pull_request(make_mapper):
    # pull_request_read (method=get) returns a MinimalPullRequest. It must map a
    # PullRequest and nothing else: no Commit, no direct MERGED_VIA edge.
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "github/pull_request_read_42.json",
        "github",
        "pull_request_read",
        call_id="pr-call",
    )
    assert type_counts(graph) == {"PullRequest": 1, "ToolCall": 1}
    pull = node_props(graph, "PullRequest", pr_key(42))
    assert pull["number"] == 42
    assert pull["title"] == "checkout: new tax rounding"
    assert pull["state"] == "closed"
    assert pull["merged"] is True
    assert pull["time"] == "2026-11-15T10:01:00Z"
    assert graph.node_keys("Commit") == []
    assert graph.db.execute(
        "MATCH ()-[r:MERGED_VIA]->() RETURN count(r) AS n"
    ).fetchall()[0]["n"] == 0


def test_non_detail_pr_method_maps_no_pull_request(make_mapper):
    # Other pull_request_read methods (files, diff, comments) carry no root
    # ``number`` and must not become PullRequest records.
    graph, mapper = make_mapper()
    files = [
        {"filename": "src/checkout/tax.py", "status": "modified", "additions": 40}
    ]
    result = mapper.map_call(
        "github",
        "pull_request_read",
        redact(files),
        call_id="pr-files",
        called_at=CALL_TIME,
    )
    assert graph.node_keys("PullRequest") == []
    assert result.nodes == []
    assert counts(graph) == (0, 0)


def test_merged_via_join_links_commit_to_pr_in_both_orders(make_mapper):
    for order in ("commits_first", "prs_first"):
        graph, mapper = make_mapper()
        if order == "commits_first":
            map_fixture(
                mapper, "github/list_commits.json", "github", "list_commits",
                call_id="g1",
            )
            map_fixture(
                mapper, "github/list_pull_requests.json", "github",
                "list_pull_requests", call_id="g2",
            )
            edge_call = "g2"
        else:
            map_fixture(
                mapper, "github/list_pull_requests.json", "github",
                "list_pull_requests", call_id="g1",
            )
            map_fixture(
                mapper, "github/list_commits.json", "github", "list_commits",
                call_id="g2",
            )
            edge_call = "g2"
        assert mapper.join_stats()[PR_RULE] == {"matched": 5, "dangling": 0}
        merged = edge_props(
            graph, "MERGED_VIA", "Commit", commit_key(SHA), "PullRequest", pr_key(42)
        )
        assert merged["call_ids"] == [edge_call]
        assert merged["join_key"] == PR_RULE
        assert merged["join_value"] == "demo/shop/42"
        assert graph.db.execute(
            "MATCH (:Commit)-[r:MERGED_VIA]->(:PullRequest) RETURN count(r) AS n"
        ).fetchall()[0]["n"] == 5
        assert graph.db.execute(
            "MATCH (:PullRequest)-[r:MERGED_VIA]->(:Commit) RETURN count(r) AS n"
        ).fetchall()[0]["n"] == 0


def test_source_time_is_stored_and_call_time_is_not_substituted(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "github/get_commit.json",
        "github",
        "get_commit",
        call_id="commit-call",
    )
    commit = node_props(graph, "Commit", commit_key(SHA))
    assert commit["time"] == "2026-11-15T10:01:00Z"
    assert commit["time"] != CALL_TIME
    tool_call = node_props(graph, "ToolCall", "commit-call")
    assert tool_call["called_at"] == CALL_TIME


def test_alert_time_is_active_since_not_a_fabricated_fired_at(make_mapper):
    # The demo rule holds for 0s, so activeAt is the firing start. The mapper
    # stores activeAt verbatim and never adds the hold duration.
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "grafana/alerting_rules_read_checkout.json",
        "grafana",
        "alerting_rules_read",
        call_id="a1",
    )
    alert = node_props(graph, "Alert", "CheckoutHigh5xx/shop/checkout-7f9c")
    assert alert["time"] == "2026-11-15T10:05:00Z"
    assert alert["state"] == "firing"


def test_pod_identity_is_namespace_and_name(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list")

    assert graph.node_keys("Pod") == [
        "shop/cart-5d8b",
        "shop/catalog-6c7d",
        "shop/checkout-7f9c",
        "shop/payments-9a1b",
        "staging/cart-5d8b",
        "staging/checkout-7f9c",
    ]
    for key in graph.node_keys("Pod"):
        namespace, name = key.split("/", 1)
        pod = node_props(graph, "Pod", key)
        assert (pod["namespace"], pod["name"]) == (namespace, name)

    shop = node_props(graph, "Pod", "shop/checkout-7f9c")
    staging = node_props(graph, "Pod", "staging/checkout-7f9c")
    assert shop["name"] == staging["name"] == "checkout-7f9c"
    assert shop["namespace"] == "shop"
    assert staging["namespace"] == "staging"
    assert shop["time"] == "2026-11-15T10:03:00Z"
    assert len(graph.node_keys("ImageTag")) == 5

    runs = graph.db.execute(
        "MATCH (:Pod)-[r:RUNS_IMAGE]->(:ImageTag) RETURN count(r) AS n"
    ).fetchall()
    assert runs[0]["n"] == 6
    shop_run = edge_props(
        graph, "RUNS_IMAGE", "Pod", "shop/checkout-7f9c", "ImageTag", f"ghcr.io/demo/shop-checkout:{SHA}"
    )
    staging_run = edge_props(
        graph,
        "RUNS_IMAGE",
        "Pod",
        "staging/checkout-7f9c",
        "ImageTag",
        f"ghcr.io/demo/shop-checkout:{STAGING_SHA}",
    )
    assert shop_run["call_ids"] == ["call-1"]
    assert staging_run["call_ids"] == ["call-1"]


def test_image_tag_join_works_in_both_fetch_orders(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )
    assert mapper.join_stats()[IMAGE_RULE] == {"matched": 0, "dangling": 5}
    pending = [entry for entry in mapper.dangling() if entry.rule == IMAGE_RULE]
    assert len(pending) == 5
    checkout = next(entry for entry in pending if entry.missing_value == SHA)
    assert checkout.node_label == "ImageTag"
    assert checkout.node_key == f"ghcr.io/demo/shop-checkout:{SHA}"
    assert checkout.missing_label == "Commit"
    assert checkout.produced_by == "github"
    map_fixture(
        mapper, "github/get_commit.json", "github", "get_commit", call_id="g1"
    )
    assert mapper.join_stats()[IMAGE_RULE] == {"matched": 1, "dangling": 4}
    assert all(
        entry.missing_value != SHA
        for entry in mapper.dangling()
        if entry.rule == IMAGE_RULE
    )
    joined = edge_props(
        graph, "BUILT_FROM", "ImageTag", f"ghcr.io/demo/shop-checkout:{SHA}", "Commit", commit_key(SHA)
    )
    assert joined["call_ids"] == ["g1"]
    assert joined["join_key"] == IMAGE_RULE
    assert joined["join_value"] == SHA

    graph, mapper = make_mapper()
    map_fixture(
        mapper, "github/get_commit.json", "github", "get_commit", call_id="g1"
    )
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )
    assert mapper.join_stats()[IMAGE_RULE] == {"matched": 1, "dangling": 4}
    joined = edge_props(
        graph, "BUILT_FROM", "ImageTag", f"ghcr.io/demo/shop-checkout:{SHA}", "Commit", commit_key(SHA)
    )
    assert joined["call_ids"] == ["k1"]
    assert joined["join_key"] == IMAGE_RULE
    assert joined["join_value"] == SHA


def test_image_tag_join_normalises_v_prefix_and_case(make_mapper):
    short_sha = "abc1234def"
    commit = {
        "sha": short_sha,
        "commit": {
            "message": "short tag",
            "committer": {"date": "2026-11-15T10:01:00Z"},
        },
    }
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "github/get_commit.json",
        "github",
        "get_commit",
        call_id="g1",
        payload=commit,
    )
    pod = copy.deepcopy(fixture_payload("kubernetes/pods_get.json"))
    pod["spec"]["containers"][0]["image"] = (
        f"ghcr.io/demo/shop-checkout:V{short_sha.upper()}"
    )
    map_fixture(
        mapper,
        "kubernetes/pods_get.json",
        "kubernetes",
        "pods_get",
        call_id="k1",
        payload=pod,
    )

    tag_key = f"ghcr.io/demo/shop-checkout:V{short_sha.upper()}"
    assert tag_key in graph.node_keys("ImageTag")
    joined = edge_props(
        graph, "BUILT_FROM", "ImageTag", tag_key, "Commit", commit_key(short_sha)
    )
    assert joined["join_value"] == short_sha
    assert mapper.join_stats()[IMAGE_RULE] == {"matched": 1, "dangling": 0}

    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "github/get_commit.json",
        "github",
        "get_commit",
        call_id="g1",
        payload=commit,
    )
    near_miss = copy.deepcopy(pod)
    near_miss["spec"]["containers"][0]["image"] = (
        f"ghcr.io/demo/shop-checkout:V{short_sha.upper()[:-1]}"
    )
    map_fixture(
        mapper,
        "kubernetes/pods_get.json",
        "kubernetes",
        "pods_get",
        call_id="k2",
        payload=near_miss,
    )
    # One dangling per side: the Commit lacks an ImageTag, the near-miss
    # ImageTag lacks a Commit.
    assert mapper.join_stats()[IMAGE_RULE] == {"matched": 0, "dangling": 2}
    assert edge_props(
        graph,
        "BUILT_FROM",
        "ImageTag",
        f"ghcr.io/demo/shop-checkout:V{short_sha.upper()[:-1]}",
        "Commit",
        commit_key(short_sha),
    ) is None


def test_v_prefixed_full_sha_tags_stay_distinct_and_join(make_mapper):
    # Fix #5: two different 40-hex SHAs carrying a ``v`` prefix must survive
    # redaction as distinct ImageTag keys and join to their own Commits. No
    # shared placeholder node, no redaction marker as a key or join value.
    sha_a = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
    sha_b = "8bfb4e1aa590eab8f08f837b97acf5803a5737ed"
    graph, mapper = make_mapper()
    for sha, num, call_id in ((sha_a, 42, "g1"), (sha_b, 41, "g2")):
        mapper.map_call(
            "github",
            "get_commit",
            redact(
                {
                    "sha": sha,
                    "commit": {
                        "message": f"change (#{num})",
                        "committer": {"date": CALL_TIME},
                    },
                }
            ),
            call_id=call_id,
            called_at=CALL_TIME,
            args=GITHUB_ARGS,
        )
    pod_a = copy.deepcopy(fixture_payload("kubernetes/pods_get.json"))
    pod_a["spec"]["containers"][0]["image"] = f"ghcr.io/demo/shop-checkout:v{sha_a}"
    pod_b = copy.deepcopy(fixture_payload("kubernetes/pods_get.json"))
    pod_b["metadata"]["name"] = "cart-5d8b"
    pod_b["spec"]["containers"][0]["image"] = f"ghcr.io/demo/shop-cart:v{sha_b}"

    assert redact(pod_a)["spec"]["containers"][0]["image"] == (
        f"ghcr.io/demo/shop-checkout:v{sha_a}"
    )
    map_fixture(
        mapper, "kubernetes/pods_get.json", "kubernetes", "pods_get",
        call_id="k1", payload=pod_a,
    )
    map_fixture(
        mapper, "kubernetes/pods_get.json", "kubernetes", "pods_get",
        call_id="k2", payload=pod_b,
    )

    assert graph.node_keys("ImageTag") == [
        f"ghcr.io/demo/shop-cart:v{sha_b}", f"ghcr.io/demo/shop-checkout:v{sha_a}",
    ]
    assert mapper.join_stats()[IMAGE_RULE] == {"matched": 2, "dangling": 0}
    for sha, repo in ((sha_a, "shop-checkout"), (sha_b, "shop-cart")):
        joined = edge_props(
            graph, "BUILT_FROM", "ImageTag", f"ghcr.io/demo/{repo}:v{sha}", "Commit", commit_key(sha)
        )
        assert joined["join_value"] == sha
    assert REDACTED not in graph.node_keys("ImageTag")
    assert REDACTED not in graph.node_keys("Commit")


def test_an_orphaned_reread_clears_stale_pod_owner_fields(make_mapper):
    # Review of 7f53a08: a ReplicaSet-owned read followed by an orphaned read
    # of the same Pod must not keep deriving a Deployment from stale owner
    # fields. The clearing happens at the mapper boundary, like container
    # status, so the stored props (and thus derive) see the new observation.
    graph, mapper = make_mapper()
    key = "shop/checkout-7f9c"
    owned = copy.deepcopy(fixture_payload("kubernetes/pods_get.json"))
    owned["metadata"]["ownerReferences"] = [
        {"kind": "ReplicaSet", "name": "checkout-7f9c", "controller": True}
    ]
    map_fixture(
        mapper, "kubernetes/pods_get.json", "kubernetes", "pods_get",
        call_id="k1", payload=owned,
    )
    props = node_props(graph, "Pod", key)
    assert props["owner_kind"] == "ReplicaSet"
    assert props["owner_name"] == "checkout-7f9c"
    assert props["template_hash"] == "7f9c"
    assert [
        t["kind"] for t in derive([{"type": "Pod", "key": key, "props": props}])
    ] == ["Deployment"]

    orphaned = copy.deepcopy(fixture_payload("kubernetes/pods_get.json"))
    orphaned["metadata"].pop("ownerReferences", None)
    orphaned["metadata"]["labels"].pop("pod-template-hash", None)
    map_fixture(
        mapper, "kubernetes/pods_get.json", "kubernetes", "pods_get",
        call_id="k2", payload=orphaned,
    )
    props = node_props(graph, "Pod", key)
    assert props.get("owner_kind") is None
    assert props.get("owner_name") is None
    assert props.get("template_hash") is None
    assert derive([{"type": "Pod", "key": key, "props": props}]) == []


def test_alert_join_works_in_both_fetch_orders(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "grafana/alerting_rules_read_checkout.json",
        "grafana",
        "alerting_rules_read",
        call_id="a1",
    )
    assert mapper.join_stats()[ALERT_RULE] == {"matched": 0, "dangling": 1}
    pending = [entry for entry in mapper.dangling() if entry.rule == ALERT_RULE]
    assert len(pending) == 1
    assert pending[0].node_label == "Alert"
    assert pending[0].node_key == "CheckoutHigh5xx/shop/checkout-7f9c"
    assert pending[0].missing_label == "Pod"
    assert pending[0].missing_value == "shop/checkout-7f9c"
    assert pending[0].produced_by == "kubernetes"
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )
    # The checkout Alert matched; the other five Pods now dangle on the Alert
    # side (reverse-side dangling, fix #6).
    assert mapper.join_stats()[ALERT_RULE] == {"matched": 1, "dangling": 5}
    remaining = [entry for entry in mapper.dangling() if entry.rule == ALERT_RULE]
    assert all(entry.node_label == "Pod" for entry in remaining)
    assert all(entry.missing_label == "Alert" for entry in remaining)
    assert all(entry.produced_by == "grafana" for entry in remaining)
    fired = edge_props(
        graph,
        "FIRED_ON",
        "Alert",
        "CheckoutHigh5xx/shop/checkout-7f9c",
        "Pod",
        "shop/checkout-7f9c",
    )
    assert fired["call_ids"] == ["k1"]
    assert fired["join_key"] == ALERT_RULE
    assert fired["join_value"] == "shop/checkout-7f9c"

    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )
    map_fixture(
        mapper,
        "grafana/alerting_rules_read_checkout.json",
        "grafana",
        "alerting_rules_read",
        call_id="a1",
    )
    assert mapper.join_stats()[ALERT_RULE] == {"matched": 1, "dangling": 5}
    fired = edge_props(
        graph,
        "FIRED_ON",
        "Alert",
        "CheckoutHigh5xx/shop/checkout-7f9c",
        "Pod",
        "shop/checkout-7f9c",
    )
    assert fired["call_ids"] == ["a1"]


def test_unrelated_alert_stays_dangling(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "grafana/alerting_rules_read_unrelated.json",
        "grafana",
        "alerting_rules_read",
        call_id="a1",
    )
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )

    # 1 Alert-side (no such Pod) + 6 Pod-side (no Alert) dangling.
    assert mapper.join_stats()[ALERT_RULE] == {"matched": 0, "dangling": 7}
    assert graph.db.execute(
        "MATCH (:Alert)-[r:FIRED_ON]->(:Pod) RETURN count(r) AS n"
    ).fetchall()[0]["n"] == 0
    dangling = [entry for entry in mapper.dangling() if entry.rule == ALERT_RULE]
    assert len(dangling) == 7
    entry = next(entry for entry in dangling if entry.node_label == "Alert")
    assert entry.node_key == "PrometheusConfigReloadFailed/monitoring/prometheus-0"
    assert entry.missing_label == "Pod"
    assert entry.missing_value == "monitoring/prometheus-0"
    assert entry.produced_by == "kubernetes"


def test_alert_join_is_exact_after_normalising(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )
    upper = {
        "alerts": [
            {
                "labels": {
                    "alertname": "CheckoutHigh5xx",
                    "namespace": "SHOP",
                    "pod": "CHECKOUT-7F9C",
                },
                "annotations": {},
                "state": "firing",
                "activeAt": "2026-11-15T10:05:00Z",
                "value": "0.42",
            }
        ]
    }
    map_fixture(
        mapper,
        "grafana/alerting_rules_read_checkout.json",
        "grafana",
        "alerting_rules_read",
        call_id="a1",
        payload=upper,
    )
    fired = edge_props(
        graph,
        "FIRED_ON",
        "Alert",
        "CheckoutHigh5xx/SHOP/CHECKOUT-7F9C",
        "Pod",
        "shop/checkout-7f9c",
    )
    assert fired["join_value"] == "shop/checkout-7f9c"

    near_miss = copy.deepcopy(upper)
    near_miss["alerts"][0]["labels"]["pod"] = "CHECKOUT-7F9"
    map_fixture(
        mapper,
        "grafana/alerting_rules_read_checkout.json",
        "grafana",
        "alerting_rules_read",
        call_id="a2",
        payload=near_miss,
    )
    assert graph.db.execute(
        "MATCH (:Alert)-[r:FIRED_ON]->(:Pod) RETURN count(r) AS n"
    ).fetchall()[0]["n"] == 1
    # 5 unmatched Pods + 1 near-miss Alert.
    assert mapper.join_stats()[ALERT_RULE] == {"matched": 1, "dangling": 6}


def test_reverse_dangling_commit_first_missing_imagetag(make_mapper):
    # Fix #6: a Commit fetched before any Pod records a reverse-side hint that
    # an ImageTag is missing, produced by kubernetes, and clears on arrival.
    graph, mapper = make_mapper()
    map_fixture(
        mapper, "github/get_commit.json", "github", "get_commit", call_id="g1"
    )
    pending = [entry for entry in mapper.dangling() if entry.rule == IMAGE_RULE]
    assert len(pending) == 1
    assert pending[0].node_label == "Commit"
    assert pending[0].node_key == commit_key(SHA)
    assert pending[0].missing_label == "ImageTag"
    assert pending[0].missing_value == SHA
    assert pending[0].produced_by == "kubernetes"
    map_fixture(
        mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list", call_id="k1"
    )
    assert all(
        entry.missing_value != SHA
        for entry in mapper.dangling()
        if entry.rule == IMAGE_RULE
    )
    assert mapper.join_stats()[IMAGE_RULE]["matched"] == 1


def test_reverse_dangling_pod_first_missing_alert(make_mapper):
    # Fix #6: Pods fetched before any Alert record reverse-side hints that an
    # Alert is missing, produced by grafana; the matching one clears.
    graph, mapper = make_mapper()
    map_fixture(
        mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list", call_id="k1"
    )
    pending = [entry for entry in mapper.dangling() if entry.rule == ALERT_RULE]
    assert len(pending) == 6
    assert all(entry.node_label == "Pod" for entry in pending)
    assert all(entry.missing_label == "Alert" for entry in pending)
    assert all(entry.produced_by == "grafana" for entry in pending)
    map_fixture(
        mapper,
        "grafana/alerting_rules_read_checkout.json",
        "grafana",
        "alerting_rules_read",
        call_id="a1",
    )
    remaining = [entry for entry in mapper.dangling() if entry.rule == ALERT_RULE]
    assert len(remaining) == 5
    assert all(
        entry.missing_value != "shop/checkout-7f9c" for entry in remaining
    )
    assert mapper.join_stats()[ALERT_RULE]["matched"] == 1


@pytest.mark.parametrize(
    "pr,expected_edges",
    [
        (
            {"number": 42, "title": "t", "state": "closed",
             "merged": True, "merged_at": "2026-11-15T10:01:00Z"},
            1,
        ),
        (
            {"number": 42, "title": "t", "state": "open",
             "merged": False, "merged_at": None},
            0,
        ),
        (
            {"number": 42, "title": "t", "state": "closed",
             "merged": False, "merged_at": None},
            0,
        ),
        (
            {"number": 42, "title": "t", "state": "closed",
             "merged": True, "merged_at": None},
            0,
        ),
        (
            {"number": 42, "title": "t", "state": "closed", "merged": True},
            0,
        ),
    ],
)
def test_merged_via_requires_real_merge_evidence(make_mapper, pr, expected_edges):
    # Fix #7: an open PR (even one whose head SHA a Commit references) and a
    # closed-but-unmerged PR are not MERGED_VIA targets. Round 2: the gate is
    # a non-empty merged_at only; merged=true without it never links.
    graph, mapper = make_mapper()
    mapper.map_call(
        "github", "pull_request_read", redact(pr), call_id="g1", called_at=CALL_TIME,
        args=GITHUB_ARGS,
    )
    mapper.map_call(
        "github",
        "get_commit",
        redact(
            {
                "sha": SHA,
                "commit": {
                    "message": "checkout: new tax rounding (#42)",
                    "committer": {"date": CALL_TIME},
                },
            }
        ),
        call_id="g2",
        called_at=CALL_TIME,
        args=GITHUB_ARGS,
    )
    assert graph.db.execute(
        "MATCH (:Commit)-[r:MERGED_VIA]->(:PullRequest) RETURN count(r) AS n"
    ).fetchall()[0]["n"] == expected_edges
    assert mapper.join_stats()[PR_RULE]["matched"] == expected_edges


@pytest.mark.parametrize(
    "message,expected",
    [
        ("checkout: new tax rounding (#42)", "42"),
        ("Merge pull request #42 from maya/checkout-tax", "42"),
        ("Merge pull request #42 from demo/feature/checkout-tax", "42"),
        ("plain message with no link", None),
        ("rebase merge leaves no link", None),
        ("feat: add (#42) trailing text", None),
        ("Merge pull request #42 from maya", None),
        ("Merge pull request #42 from demo/checkout-tax trailing prose", None),
        ("Merge pull request #42 from demo/checkout-tax\tprose", None),
        ("Merge pull request #42 from /checkout-tax", None),
        ("Merge pull request #42 from demo/", None),
        ("Multi-line\n\nbody (#99)", None),
    ],
)
def test_pr_number_recognises_exactly_two_first_line_formats(message, expected):
    assert _pr_number(message) == expected


def test_commit_fixtures_match_v2_1_0_minimal_shape():
    # Fix #11: get_commit (detail=stats) carries file metadata without patch;
    # list_commits (detail=none) omits files and stats. GitHub users are
    # MinimalUser (profile_url), never raw users (html_url/node_id/type).
    forbidden_user_fields = {"html_url", "node_id", "type", "site_admin"}

    commit = fixture_payload("github/get_commit.json")
    assert "stats" in commit
    assert commit["files"]
    for file in commit["files"]:
        assert "patch" not in file
        assert set(file) <= {"filename", "status", "additions", "deletions", "changes"}
    for user in (commit["author"], commit["committer"]):
        assert "profile_url" in user
        assert not (set(user) & forbidden_user_fields)
    for git_author in (commit["commit"]["author"], commit["commit"]["committer"]):
        assert set(git_author) <= {"name", "email", "date"}

    commits = fixture_payload("github/list_commits.json")
    assert commits
    for entry in commits:
        assert "files" not in entry
        assert "stats" not in entry
        for user in (entry["author"], entry["committer"]):
            assert "profile_url" in user
            assert not (set(user) & forbidden_user_fields)


def test_qualified_commit_and_image_keys_join_on_the_tag_value(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )
    map_fixture(
        mapper, "github/get_commit.json", "github", "get_commit", call_id="g1"
    )

    image = f"ghcr.io/demo/shop-checkout:{SHA}"
    assert image in graph.node_keys("ImageTag")
    assert graph.node_keys("Commit") == [commit_key(SHA)]
    rows = graph.db.execute(
        "MATCH (n {key: $key}) RETURN labels(n)[0] AS label, count(n) AS n",
        {"key": image},
    ).fetchall()
    assert {row["label"]: row["n"] for row in rows} == {"ImageTag": 1}
    assert graph.db.execute(
        "MATCH (:ImageTag {key: $tag})-[r:BUILT_FROM]->(:Commit {key: $commit}) "
        "RETURN count(r) AS n",
        {"tag": image, "commit": commit_key(SHA)},
    ).fetchall()[0]["n"] == 1
    assert graph.db.execute(
        "MATCH (:ImageTag {key: $key})-[r]->(:ImageTag {key: $key}) "
        "RETURN count(r) AS n",
        {"key": image},
    ).fetchall()[0]["n"] == 0
    assert graph.db.execute(
        "MATCH (:Commit)-[r:BUILT_FROM]->(:ImageTag) RETURN count(r) AS n"
    ).fetchall()[0]["n"] == 0


def test_node_cap_stops_adding_nodes_and_sets_truncated(make_mapper):
    graph, mapper = make_mapper(node_cap=3)
    result = map_fixture(
        mapper,
        "github/list_pull_requests.json",
        "github",
        "list_pull_requests",
    )

    assert mapper.truncated
    assert mapper.node_count == 3
    assert counts(graph) == (3, 2)
    assert type_counts(graph)["ToolCall"] == 1
    assert result.tool_call_written

    graph, mapper = make_mapper(node_cap=1)
    result = map_fixture(
        mapper, "github/get_commit.json", "github", "get_commit"
    )
    assert mapper.truncated
    assert counts(graph) == (1, 0)
    assert type_counts(graph) == {"ToolCall": 1}
    assert result.tool_call_written
    assert result.nodes == []


def test_secret_resource_maps_to_nothing(make_mapper, tmp_path):
    mapping = tmp_path / "kubernetes.yaml"
    mapping.write_text(
        """
server: kubernetes
tools:
  resources_get:
    each: "$"
    node: Pod
    key: [metadata.namespace, metadata.name]
    props:
      name: metadata.name
      namespace: metadata.namespace
""".strip()
        + "\n",
        encoding="utf-8",
    )
    mappings = load_mappings(tmp_path)
    graph = SessionGraph()
    try:
        mapper = Mapper(graph, mappings)
        result = mapper.map_call(
            "kubernetes",
            "resources_get",
            redact(fixture_payload("kubernetes/secret_get.json")),
            call_id="s1",
            called_at=CALL_TIME,
        )
        assert result.skipped_secrets == 1
        assert not result.tool_call_written
        assert counts(graph) == (0, 0)
    finally:
        graph.close()


def test_nested_secret_subobject_is_banned_before_each(tmp_path):
    # Fix #1: the ban runs before ``each`` applies, so a mapping that selects
    # $.data cannot reach into a Secret subobject.
    mapping = tmp_path / "kubernetes.yaml"
    mapping.write_text(
        """
server: kubernetes
tools:
  resources_get:
    each: "$.data"
    node: Pod
    key: opaque
    props:
      name: opaque
""".strip()
        + "\n",
        encoding="utf-8",
    )
    mappings = load_mappings(tmp_path)
    graph = SessionGraph()
    try:
        mapper = Mapper(graph, mappings)
        result = mapper.map_call(
            "kubernetes",
            "resources_get",
            redact({"kind": "Secret", "data": {"opaque": "c2VjcmV0"}}),
            call_id="s1",
            called_at=CALL_TIME,
        )
        assert result.skipped_secrets == 1
        assert not result.tool_call_written
        assert counts(graph) == (0, 0)
    finally:
        graph.close()


def test_secret_in_a_list_is_skipped_but_the_pod_is_mapped(tmp_path):
    mapping = tmp_path / "kubernetes.yaml"
    mapping.write_text(
        """
server: kubernetes
tools:
  resources_get:
    each: "$[*]"
    node: Pod
    key: [metadata.namespace, metadata.name]
    props:
      name: metadata.name
      namespace: metadata.namespace
""".strip()
        + "\n",
        encoding="utf-8",
    )
    mappings = load_mappings(tmp_path)
    secret = fixture_payload("kubernetes/secret_get.json")
    pod = fixture_payload("kubernetes/pods_get.json")
    graph = SessionGraph()
    try:
        mapper = Mapper(graph, mappings)
        result = mapper.map_call(
            "kubernetes",
            "resources_get",
            redact([secret, pod]),
            call_id="s1",
            called_at=CALL_TIME,
        )
        assert result.skipped_secrets == 1
        assert graph.node_keys("Pod") == ["shop/checkout-7f9c"]
        assert counts(graph) == (2, 1)
    finally:
        graph.close()


def test_tool_without_a_mapping_writes_nothing(make_mapper):
    graph, mapper = make_mapper()
    result = mapper.map_call(
        "github",
        "get_issue",
        redact(fixture_payload("github/pull_request_read_42.json")),
        call_id="x1",
        called_at=CALL_TIME,
    )
    assert counts(graph) == (0, 0)
    assert not result.tool_call_written
    assert result.nodes == []


def test_empty_mapped_list_writes_a_tool_call(make_mapper):
    # Fix #9: a mapped call that legitimately returns [] still logs its
    # ToolCall. Malformed results and unmapped tools write nothing.
    graph, mapper = make_mapper()
    result = mapper.map_call(
        "kubernetes", "pods_list", redact([]), call_id="e1", called_at=CALL_TIME
    )
    assert result.tool_call_written
    assert counts(graph) == (1, 0)
    assert type_counts(graph) == {"ToolCall": 1}

    graph, mapper = make_mapper()
    malformed = mapper.map_call(
        "kubernetes",
        "pods_list",
        redact("not yaml: ["),
        call_id="e2",
        called_at=CALL_TIME,
    )
    assert not malformed.tool_call_written
    assert counts(graph) == (0, 0)


def test_json_text_and_structured_payloads_map_identically(make_mapper):
    structured_graph, structured_mapper = make_mapper()
    text_graph, text_mapper = make_mapper()

    map_fixture(
        structured_mapper,
        "github/list_pull_requests.json",
        "github",
        "list_pull_requests",
        call_id="s1",
    )
    text_mapper.map_call(
        "github",
        "list_pull_requests",
        redact(fixture_text("github/list_pull_requests.json")),
        call_id="t1",
        called_at=CALL_TIME,
        args=GITHUB_ARGS,
    )
    assert counts(structured_graph) == counts(text_graph) == (6, 5)

    structured_graph, structured_mapper = make_mapper()
    text_graph, text_mapper = make_mapper()
    map_fixture(
        structured_mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="s2",
    )
    text_mapper.map_call(
        "kubernetes",
        "pods_list",
        redact(fixture_text("kubernetes/pods_list.json")),
        call_id="t2",
        called_at=CALL_TIME,
    )
    assert counts(structured_graph) == counts(text_graph) == (12, 17)


def test_kubernetes_list_maps_text_not_compact_rows(make_mapper):
    # Fix #3: v0.1.3 list structuredContent is compact table rows with no image
    # or start time. The list tools map the YAML text; pods_get keeps the full
    # structured object.
    assert MAPPINGS.tool("kubernetes", "pods_list")[1][0].source == "text"
    assert MAPPINGS.tool("kubernetes", "pods_list_in_namespace")[1][0].source == "text"
    assert MAPPINGS.tool("kubernetes", "pods_get")[1][0].source == "structured"

    graph, mapper = make_mapper()
    map_fixture(
        mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list", call_id="k1"
    )
    assert len(graph.node_keys("Pod")) == 6
    assert len(graph.node_keys("ImageTag")) == 5

    # Mapping the compact rows instead would yield no Pods (no metadata/spec).
    rows_graph, rows_mapper = make_mapper()
    rows_mapper.map_call(
        "kubernetes",
        "pods_list",
        redact(fixture_structured("kubernetes/pods_list.json")),
        call_id="k2",
        called_at=CALL_TIME,
    )
    assert rows_graph.node_keys("Pod") == []

    # pods_get maps the full structured Pod object.
    get_graph, get_mapper = make_mapper()
    get_mapper.map_call(
        "kubernetes",
        "pods_get",
        redact(fixture_structured("kubernetes/pods_get.json")),
        call_id="k3",
        called_at=CALL_TIME,
    )
    assert get_graph.node_keys("Pod") == ["shop/checkout-7f9c"]


def test_replaying_pods_upserts_without_duplicates(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )
    map_fixture(
        mapper,
        "kubernetes/pods_list_in_namespace.json",
        "kubernetes",
        "pods_list_in_namespace",
        call_id="k2",
    )
    map_fixture(
        mapper,
        "kubernetes/pods_get.json",
        "kubernetes",
        "pods_get",
        call_id="k3",
    )

    assert counts(graph) == (14, 27)
    assert type_counts(graph) == {"Pod": 6, "ImageTag": 5, "ToolCall": 3}
    run = edge_props(
        graph, "RUNS_IMAGE", "Pod", "shop/checkout-7f9c", "ImageTag", f"ghcr.io/demo/shop-checkout:{SHA}"
    )
    assert run["call_ids"] == ["k1", "k2", "k3"]
    assert graph.db.execute(
        "MATCH (:Pod)-[r:RUNS_IMAGE]->(:ImageTag) RETURN count(r) AS n"
    ).fetchall()[0]["n"] == 6


def test_no_redaction_marker_becomes_a_key_or_join_value(make_mapper):
    # Fix #5: across a full multi-server scenario no node key and no join value
    # is ever the redaction placeholder, nor contains one (round 2).
    graph, mapper = make_mapper()
    map_fixture(
        mapper, "github/list_commits.json", "github", "list_commits", call_id="g1"
    )
    map_fixture(
        mapper, "github/list_pull_requests.json", "github", "list_pull_requests",
        call_id="g2",
    )
    map_fixture(
        mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list", call_id="k1"
    )
    map_fixture(
        mapper, "grafana/alerting_rules_read_checkout.json", "grafana",
        "alerting_rules_read", call_id="a1",
    )
    for label in ("Alert", "Pod", "ImageTag", "Commit", "PullRequest", "ToolCall"):
        assert all(
            REDACTED.lower() not in key.lower() for key in graph.node_keys(label)
        )
    join_values = graph.db.execute(
        "MATCH ()-[r]->() WHERE r.join_value IS NOT NULL "
        "RETURN r.join_value AS v"
    ).fetchall()
    assert join_values
    assert all(REDACTED.lower() not in row["v"].lower() for row in join_values)


def test_partially_redacted_tags_never_share_an_imagetag(make_mapper):
    # Round-2 fix #1: two distinct high-entropy release tags both redact to
    # release.[REDACTED]. A marker-containing tag must not become a shared
    # ImageTag identity, a RUNS_IMAGE target or a join value. The full-SHA
    # exemption still holds.
    tag_a = "release.Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7"
    tag_b = "release.aB8cD7eF6gH5iJ4kL3mN2oP1qR0sT9uV8wX7yZ6"
    assert redact({"image": f"ghcr.io/demo/test:{tag_a}"})["image"] == (
        "ghcr.io/demo/test:release.[REDACTED]"
    )
    assert redact({"image": f"ghcr.io/demo/test:{tag_b}"})["image"] == (
        "ghcr.io/demo/test:release.[REDACTED]"
    )

    graph, mapper = make_mapper()
    for name, tag, call_id in (
        ("review-pod-0", tag_a, "k1"),
        ("review-pod-1", tag_b, "k2"),
    ):
        pod = copy.deepcopy(fixture_payload("kubernetes/pods_get.json"))
        pod["metadata"]["name"] = name
        pod["spec"]["containers"][0]["image"] = f"ghcr.io/demo/test:{tag}"
        map_fixture(
            mapper, "kubernetes/pods_get.json", "kubernetes", "pods_get",
            call_id=call_id, payload=pod,
        )

    assert graph.node_keys("Pod") == ["shop/review-pod-0", "shop/review-pod-1"]
    assert graph.node_keys("ImageTag") == []
    assert graph.db.execute(
        "MATCH (:Pod)-[r:RUNS_IMAGE]->(:ImageTag) RETURN count(r) AS n"
    ).fetchall()[0]["n"] == 0
    assert mapper.join_stats()[IMAGE_RULE] == {"matched": 0, "dangling": 0}
    assert all(
        REDACTED.lower() not in entry.missing_value.lower()
        for entry in mapper.dangling()
    )

    # Full-SHA exemption: a v-prefixed 40-hex tag still maps and joins.
    mapper.map_call(
        "github",
        "get_commit",
        redact(
            {
                "sha": SHA,
                "commit": {
                    "message": "checkout: new tax rounding (#42)",
                    "committer": {"date": CALL_TIME},
                },
            }
        ),
        call_id="g1",
        called_at=CALL_TIME,
        args=GITHUB_ARGS,
    )
    pod = copy.deepcopy(fixture_payload("kubernetes/pods_get.json"))
    pod["spec"]["containers"][0]["image"] = f"ghcr.io/demo/shop-checkout:v{SHA}"
    map_fixture(
        mapper, "kubernetes/pods_get.json", "kubernetes", "pods_get",
        call_id="k3", payload=pod,
    )
    assert graph.node_keys("ImageTag") == [f"ghcr.io/demo/shop-checkout:v{SHA}"]
    assert mapper.join_stats()[IMAGE_RULE] == {"matched": 1, "dangling": 0}
    joined = edge_props(graph, "BUILT_FROM", "ImageTag", f"ghcr.io/demo/shop-checkout:v{SHA}", "Commit", commit_key(SHA))
    assert joined["join_value"] == SHA


def test_marker_containing_join_component_is_rejected(tmp_path):
    # Round-2 fix #1: a clean node key must not smuggle a marker-containing
    # join value into the graph, even after normalisation lowercases it. The
    # Commit record comes from the reviewed GitHub source: any other server's
    # records get no repository and no qualified key (review blocker 1).
    mapping = tmp_path / "things.yaml"
    mapping.write_text(
        """
server: things
tools:
  tags_get:
    each: "$[*]"
    node: ImageTag
    key: name
    props:
      tag: tag
""".strip()
        + "\n",
        encoding="utf-8",
    )
    mappings = MappingSet(
        {**MAPPINGS.servers, "things": load_mappings(tmp_path).servers["things"]},
        dict(MAPPINGS.producers),
    )
    graph = SessionGraph()
    try:
        mapper = Mapper(graph, mappings)
        mapper.map_call(
            "things",
            "tags_get",
            redact(
                [
                    {"name": "tag-a",
                     "tag": "release.Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmN9bV8cX7"},
                    {"name": "tag-b",
                     "tag": "release.aB8cD7eF6gH5iJ4kL3mN2oP1qR0sT9uV8wX7yZ6"},
                ]
            ),
            call_id="k1",
            called_at=CALL_TIME,
        )
        mapper.map_call(
            "github",
            "get_commit",
            redact({"sha": SHA}),
            call_id="k2",
            called_at=CALL_TIME,
            args=GITHUB_ARGS,
        )
        assert graph.node_keys("ImageTag") == ["tag-a", "tag-b"]
        assert graph.node_keys("Commit") == [commit_key(SHA)]
        assert graph.db.execute(
            "MATCH (:ImageTag)-[r:BUILT_FROM]->(:Commit) RETURN count(r) AS n"
        ).fetchall()[0]["n"] == 0
        rule = "ImageTag.tag -> Commit.sha"
        # The marker values produced no join and no hint; only the clean
        # Commit side dangles, waiting for an ImageTag.
        assert mapper.join_stats()[rule] == {"matched": 0, "dangling": 1}
        entries = [entry for entry in mapper.dangling() if entry.rule == rule]
        assert len(entries) == 1
        assert entries[0].node_label == "Commit"
        assert entries[0].node_key == commit_key(SHA)
        assert entries[0].missing_value == SHA
        join_values = graph.db.execute(
            "MATCH ()-[r]->() WHERE r.join_value IS NOT NULL "
            "RETURN r.join_value AS v"
        ).fetchall()
        assert all(REDACTED.lower() not in row["v"].lower() for row in join_values)
    finally:
        graph.close()


@pytest.mark.parametrize(
    "message",
    [
        "Merge pull request #42 from demo/checkout-tax-rounding-implementation",
        "Merge pull request #42 from demo/checkout-tax-rounding-implementation"
        "\n\nSigned-off-by: Demo Bot",
        "refactor/checkout/rounding/implementation (#42)",
    ],
)
def test_valid_merge_messages_link_after_redaction(make_mapper, message):
    # Round-2 fix #2: the entropy filter used to erase long branch paths and
    # squash subjects, breaking valid approved merge messages. Both formats
    # must still link PR #42 through redaction and the mapper, in both fetch
    # orders.
    pr = {
        "number": 42, "title": "checkout: new tax rounding", "state": "closed",
        "merged": True, "merged_at": "2026-11-15T10:01:00Z",
    }
    commit = {
        "sha": SHA,
        "commit": {"message": message, "committer": {"date": CALL_TIME}},
    }
    for order in ("pr_first", "commit_first"):
        graph, mapper = make_mapper()
        if order == "pr_first":
            mapper.map_call(
                "github", "pull_request_read", redact(pr),
                call_id="g1", called_at=CALL_TIME, args=GITHUB_ARGS,
            )
            mapper.map_call(
                "github", "get_commit", redact(commit),
                call_id="g2", called_at=CALL_TIME, args=GITHUB_ARGS,
            )
        else:
            mapper.map_call(
                "github", "get_commit", redact(commit),
                call_id="g1", called_at=CALL_TIME, args=GITHUB_ARGS,
            )
            mapper.map_call(
                "github", "pull_request_read", redact(pr),
                call_id="g2", called_at=CALL_TIME, args=GITHUB_ARGS,
            )
        assert node_props(graph, "Commit", commit_key(SHA))["pr_number"] == "42"
        merged = edge_props(
            graph, "MERGED_VIA", "Commit", commit_key(SHA), "PullRequest", pr_key(42)
        )
        assert merged is not None
        assert merged["join_value"] == "demo/shop/42"
        assert mapper.join_stats()[PR_RULE] == {"matched": 1, "dangling": 0}


def test_merge_message_trailing_prose_creates_no_link(make_mapper):
    # Round-2 fix #3: a branch cannot contain spaces; trailing prose after the
    # branch is not an approved first-line format and must create no edge.
    graph, mapper = make_mapper()
    mapper.map_call(
        "github",
        "pull_request_read",
        redact(
            {
                "number": 42, "title": "t", "state": "closed",
                "merged": True, "merged_at": "2026-11-15T10:01:00Z",
            }
        ),
        call_id="g1",
        called_at=CALL_TIME,
        args=GITHUB_ARGS,
    )
    mapper.map_call(
        "github",
        "get_commit",
        redact(
            {
                "sha": SHA,
                "commit": {
                    "message":
                        "Merge pull request #42 from demo/checkout-tax trailing prose",
                    "committer": {"date": CALL_TIME},
                },
            }
        ),
        call_id="g2",
        called_at=CALL_TIME,
        args=GITHUB_ARGS,
    )
    assert graph.db.execute(
        "MATCH (:Commit)-[r:MERGED_VIA]->(:PullRequest) RETURN count(r) AS n"
    ).fetchall()[0]["n"] == 0
    assert node_props(graph, "Commit", commit_key(SHA)).get("pr_number") is None
    assert mapper.join_stats()[PR_RULE] == {"matched": 0, "dangling": 1}


def test_every_edge_carries_call_ids(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper,
        "github/list_pull_requests.json",
        "github",
        "list_pull_requests",
        call_id="g1",
    )
    map_fixture(
        mapper,
        "kubernetes/pods_list.json",
        "kubernetes",
        "pods_list",
        call_id="k1",
    )
    map_fixture(
        mapper,
        "grafana/alerting_rules_read_checkout.json",
        "grafana",
        "alerting_rules_read",
        call_id="a1",
    )
    rows = graph.db.execute(
        "MATCH ()-[r]->() RETURN r.call_ids AS call_ids"
    ).fetchall()
    assert rows
    assert all(row["call_ids"] for row in rows)

@pytest.mark.parametrize(
    "loader_name, pods, tags",
    [("SafeLoader", ["shop/checkout"], ["docker.io/repo/app:abc"]), ("CSafeLoader", [], [])],
)
def test_empty_flow_value_maps_differently_per_parser(
    make_mapper, monkeypatch, loader_name, pods, tags
):
    # Documented difference outside the load_yaml contract: libyaml rejects
    # the empty flow value '{startTime:}', so the whole result is malformed
    # and maps nothing; SafeLoader maps the Pod and its ImageTag. Real
    # kubernetes-mcp-server output is block style, where both agree.
    loader = getattr(yaml, loader_name, None)
    if loader is None:
        pytest.skip("libyaml not installed")
    monkeypatch.setattr(mapper_module, "_LOADER", loader)
    payload = (
        "- metadata: {name: checkout, namespace: shop}\n"
        '  spec: {containers: [{image: "repo/app:abc"}]}\n'
        "  status: {startTime:}\n"
    )
    graph, mapper = make_mapper()
    result = mapper.map_call(
        "kubernetes", "pods_list", payload, call_id="f1", called_at=CALL_TIME
    )
    assert graph.node_keys("Pod") == pods
    assert graph.node_keys("ImageTag") == tags
    assert result.tool_call_written == bool(pods)


def test_bracket_quoted_path_keys_reach_annotation_maps():
    # Keys the field token cannot name (Kubernetes annotation keys) are
    # addressed as ["kargo.akuity.io/authorized-stage"].
    record = {
        "metadata": {"annotations": {"kargo.akuity.io/authorized-stage": "karto:checkout"}}
    }
    assert mapper_module.resolve_one(
        record, 'metadata.annotations["kargo.akuity.io/authorized-stage"]'
    ) == "karto:checkout"
    assert mapper_module.resolve_all(record, "metadata.annotations['missing.k/x']") == []


def test_colon_to_slash_transform_and_invalid_paths():
    assert mapper_module.TRANSFORMS["colon_to_slash"]("karto:checkout") == "karto/checkout"
    assert mapper_module.TRANSFORMS["colon_to_slash"](7) == 7


def test_present_transform_marks_field_presence_for_when_filters():
    assert mapper_module.resolve_one({"dns_query": "x.example.com."}, "dns_query | present") == "yes"
    assert mapper_module.resolve_one({"dns_query": ""}, "dns_query | present") == "no"
    # A missing field resolves to None, which matches no when value.
    assert mapper_module.resolve_one({}, "dns_query | present") is None
    with pytest.raises(mapper_module.MappingError, match="invalid path"):
        mapper_module.resolve_all({}, 'metadata.annotations["unterminated]')
    with pytest.raises(mapper_module.MappingError, match="invalid path"):
        mapper_module.resolve_all({}, "metadata.annotations[]")


def full_edge_props(graph, rel_type, from_label, from_key, to_label, to_key):
    rows = graph.db.execute(
        f"""
        MATCH (a:`{from_label}` {{key: $from_key}})
              -[r:`{rel_type}`]->
              (b:`{to_label}` {{key: $to_key}})
        RETURN properties(r) AS props
        """,
        {"from_key": from_key, "to_key": to_key},
    ).fetchall()
    return dict(rows[0]["props"]) if rows else None


def test_record_edge_cites_its_rule_and_same_record_match(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list", call_id="k1"
    )
    props = full_edge_props(
        graph, "RUNS_IMAGE", "Pod", "shop/checkout-7f9c",
        "ImageTag", f"ghcr.io/demo/shop-checkout:{SHA}",
    )
    assert props["basis"] == "record"
    assert props["match"] == "same-record"
    assert props["rules"] == ["kubernetes/pods_list:Pod-[RUNS_IMAGE]->(ImageTag)"]
    assert props["call_ids"] == ["k1"]
    assert "join_key" not in props


def test_same_edge_from_two_calls_and_tools_keeps_rules_unique(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list", call_id="k1"
    )
    map_fixture(
        mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list", call_id="k2"
    )
    map_fixture(
        mapper, "kubernetes/pods_get.json", "kubernetes", "pods_get", call_id="k3"
    )
    props = full_edge_props(
        graph, "RUNS_IMAGE", "Pod", "shop/checkout-7f9c",
        "ImageTag", f"ghcr.io/demo/shop-checkout:{SHA}",
    )
    assert props["rules"] == [
        "kubernetes/pods_list:Pod-[RUNS_IMAGE]->(ImageTag)",
        "kubernetes/pods_get:Pod-[RUNS_IMAGE]->(ImageTag)",
    ]
    assert props["call_ids"] == ["k1", "k2", "k3"]
    assert props["basis"] == "record"
    assert props["match"] == "same-record"


def test_normalised_join_edge_cites_its_rule_and_match(make_mapper):
    graph, mapper = make_mapper()
    map_fixture(
        mapper, "github/get_commit.json", "github", "get_commit", call_id="g1"
    )
    map_fixture(
        mapper, "kubernetes/pods_list.json", "kubernetes", "pods_list", call_id="k1"
    )
    props = full_edge_props(
        graph, "BUILT_FROM", "ImageTag", f"ghcr.io/demo/shop-checkout:{SHA}",
        "Commit", commit_key(SHA),
    )
    assert props["basis"] == "join"
    assert props["match"] == "normalised:strip_v_prefix+lowercase"
    assert props["rules"] == [IMAGE_RULE]
    assert props["join_key"] == IMAGE_RULE
    assert props["join_value"] == SHA


def test_exact_join_edge_cites_its_rule_and_match(make_mapper):
    graph, mapper = make_mapper()
    flow_key = "shop/checkout-7f9c/shop/payments-9a1b/8080/DROPPED/POLICY_DENIED"
    flows = json.loads(
        (FIXTURES / "hubble/flows_summary.json").read_text(encoding="utf-8")
    )
    mapper.map_call(
        "hubble", "flows_summary",
        parse_payload(flows["content"][0]["text"]),
        call_id="flow", called_at=CALL_TIME,
    )
    mapper.map_call(
        "kubernetes", "pods_get",
        {"metadata": {"namespace": "shop", "name": "checkout-7f9c"}},
        call_id="pod", called_at=CALL_TIME,
    )
    rule = "Flow.src_namespace+src_pod -> Pod.namespace+name"
    props = full_edge_props(
        graph, "FROM_POD", "Flow", flow_key, "Pod", "shop/checkout-7f9c"
    )
    assert props["basis"] == "join"
    assert props["match"] == "exact"
    assert props["rules"] == [rule]
    assert props["join_key"] == rule


def test_mixed_record_and_join_edge_keeps_first_basis_and_both_rules(make_mapper):
    graph, _ = make_mapper()
    graph.upsert_node("Pod", "shop/checkout")
    graph.upsert_node("ImageTag", "repo/app:tag")
    graph.upsert_edge(
        "Pod", "shop/checkout", "ImageTag", "repo/app:tag", "RUNS_IMAGE", "c1",
        rule="kubernetes/pods_get:Pod-[RUNS_IMAGE]->(ImageTag)",
        basis="record", match="same-record",
    )
    graph.upsert_edge(
        "Pod", "shop/checkout", "ImageTag", "repo/app:tag", "RUNS_IMAGE", "c2",
        rule="Some.join -> Rule.key", basis="join", match="exact",
    )
    props = full_edge_props(
        graph, "RUNS_IMAGE", "Pod", "shop/checkout", "ImageTag", "repo/app:tag"
    )
    assert props["basis"] == "record"
    assert props["match"] == "same-record"
    assert props["rules"] == [
        "kubernetes/pods_get:Pod-[RUNS_IMAGE]->(ImageTag)",
        "Some.join -> Rule.key",
    ]
    assert props["call_ids"] == ["c1", "c2"]


def test_reserved_edge_rule_props_only_restrict_edges(make_mapper):
    graph, _ = make_mapper()
    graph.upsert_node("Policy", "shop/net", {"rules": ["allow"], "match": "exact"})
    graph.upsert_node("Pod", "shop/checkout")
    with pytest.raises(ValueError, match="reserved property names"):
        graph.upsert_edge(
            "Policy", "shop/net", "Pod", "shop/checkout", "APPLIES_TO", "c1",
            {"rules": ["forged"]},
        )


def test_an_untagged_image_is_the_latest_tag(make_mapper):
    """Docker reads an image with no tag as :latest, so both spellings are
    one ImageTag, and no repository name ever stands in for a tag."""
    graph, mapper = make_mapper()
    for call_id, name, image in (("k1", "web-a", "nginx"), ("k2", "web-b", "nginx:latest"),
                                 ("k3", "app-a", "localhost:5000/app")):
        pod = copy.deepcopy(fixture_payload("kubernetes/pods_get.json"))
        pod["metadata"]["name"] = name
        pod["spec"]["containers"][0]["image"] = image
        map_fixture(mapper, "kubernetes/pods_get.json", "kubernetes", "pods_get",
                    call_id=call_id, payload=pod)
    assert graph.node_keys("ImageTag") == [
        "docker.io/library/nginx:latest", "localhost:5000/app:latest",
    ]
