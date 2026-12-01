"""The OCI registry mapping: declared ImageDigest, the RESOLVES_TO join and
the BUILT_FROM_REVISION join from the OCI revision label (the image builder's
claim), the Alert -> Pod -> ImageTag -> ImageDigest -> Commit chain for a
release-tagged image, the synthetic checkout case, and fix_scope roles."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
import yaml
from fastmcp import Client

from karto.config import build_runtime
from karto.graph import SessionGraph
from karto.graph_tools import GraphPathTool
from karto.mapper import Mapper, load_mappings, parse_payload

ROOT = Path(__file__).resolve().parents[1]
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"  # the PR #42 merge commit
DIGEST = "sha256:c7761e58969f7edd498186641b2021e8477e1bcd230de4cf3435242da4a40d14"
REPO = "ghcr.io/demo/shop-checkout"
IMAGE = f"{REPO}:{SHA}"
ALERT = "CheckoutHigh5xx/shop/checkout-7f9c"

# The release-tagged case: a tag that is not a SHA, so the "tag = commit SHA"
# convention cannot link it and ImageTag -> ImageDigest -> Commit is the only
# route. DIGEST_V is its own digest; the label is the builder's claim.
TAG_V = "v1.4.2"
DIGEST_V = "sha256:" + "3" * 64
ALERT_V = "CheckoutRelease5xx/shop/checkout-blue"


def _info(digest: str, tag: str, revision: str) -> dict:
    return {
        "repository": REPO,
        "tag": tag,
        "digest": digest,
        "media_type": "application/vnd.oci.image.manifest.v1+json",
        "created": "2026-11-15T11:02:00Z",
        "labels": {
            "org.opencontainers.image.revision": revision,
            "org.opencontainers.image.source": "https://github.com/demo/shop",
        },
    }


POD_BLUE = {
    "metadata": {"name": "checkout-blue", "namespace": "shop", "uid": "pod-checkout-blue"},
    "spec": {"containers": [{"image": f"{REPO}:{TAG_V}"}]},
    "status": {
        "startTime": "2026-11-15T11:03:00Z",
        "containerStatuses": [{
            "name": "checkout",
            "image": f"{REPO}:{TAG_V}",
            "restartCount": 0,
            "state": {"running": {"startedAt": "2026-11-15T11:03:00Z"}},
        }],
    },
}

ALERT_BLUE = {
    "uid": "checkout-release",
    "alerts": [{
        "labels": {"alertname": "CheckoutRelease5xx", "namespace": "shop", "pod": "checkout-blue"},
        "state": "firing",
        "activeAt": "2026-11-15T11:05:00Z",
    }],
}


def test_mapping_declares_image_digest_reviewed_reads_and_both_joins():
    registry = load_mappings(ROOT / "mappings").servers["registry"]
    declared = registry.types["ImageDigest"]
    assert declared.key == ("digest",)
    assert declared.label == "Image digest"
    assert declared.time_meaning == "created_at"
    assert registry.read_tools == {"list_image_tags", "get_image_info"}
    rules = {(rule.from_label, rule.to_label): rule for rule in registry.joins}
    resolves = rules[("ImageTag", "ImageDigest")]
    assert resolves.edge_type == "RESOLVES_TO"
    assert resolves.from_paths == ("repository", "tag")
    assert resolves.to_paths == ("repository", "tag")
    built = rules[("ImageDigest", "Commit")]
    assert built.edge_type == "BUILT_FROM_REVISION"
    assert built.from_paths == ("revision_label",)
    assert built.to_paths == ("sha",)
    assert built.normalise == ("strip", "lowercase")
    assert registry.tools["get_image_info"][0].edges == ()
    # The label is normalised in the prop: strip + lowercase.
    props = registry.tools["get_image_info"][0].props
    assert props["revision_label"] == 'labels["org.opencontainers.image.revision"] | strip | lowercase'


def _fixture(relative: str) -> dict:
    return json.loads((ROOT / "fixtures" / relative).read_text())


def _commits(mapper, graph):
    mapper.map_call(
        "github", "list_commits",
        parse_payload(_fixture("github/list_commits.json")["content"][0]["text"]),
        call_id="commits", called_at="2026-11-15T10:21:02Z",
        args={"owner": "demo", "repo": "shop"},
    )
    return graph.node_keys("Commit")


def test_registry_records_map_and_join_the_pr_42_commit():
    mapping = load_mappings(ROOT / "mappings")
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping)
        mapper.map_call(
            "kubernetes", "pods_list",
            parse_payload(_fixture("kubernetes/pods_list.json")["content"][0]["text"]),
            call_id="pods", called_at="2026-11-15T10:20:00Z",
        )
        mapper.map_call(
            "registry", "list_image_tags",
            parse_payload(_fixture("registry/list_image_tags.json")["content"][0]["text"]),
            call_id="tags", called_at="2026-11-15T10:21:00Z",
        )
        mapper.map_call(
            "registry", "get_image_info",
            _fixture("registry/get_image_info.json")["structuredContent"],
            call_id="info", called_at="2026-11-15T10:21:01Z",
        )
        # Pod and registry observations share the registry-qualified identity.
        merged = graph.db.execute(
            f"MATCH (n:ImageTag) WHERE n.key = '{IMAGE}' RETURN properties(n) AS p"
        ).fetchall()[0]["p"]
        assert merged["repository"] == REPO and merged["tag"] == SHA
        assert graph.node_keys("ImageDigest") == [DIGEST]
        props = graph.db.execute(
            "MATCH (n:ImageDigest) RETURN properties(n) AS p"
        ).fetchall()[0]["p"]
        assert props["repository"] == REPO and props["tag"] == SHA
        assert props["media_type"] == "application/vnd.oci.image.manifest.v1+json"
        assert props["created"] == "2026-11-15T10:02:00Z"
        assert props["time"] == "2026-11-15T10:02:00Z" and props["time_meaning"] == "created_at"
        assert props["revision_label"] == SHA
        assert props["source_label"] == "https://github.com/demo/shop"
        # A label alone invents nothing: the join links only to a commit a
        # GitHub read has produced.
        assert graph.node_keys("Commit") == []
        resolves = graph.db.execute(
            "MATCH (a:ImageTag)-[r:RESOLVES_TO]->(b:ImageDigest) "
            "RETURN a.key AS from_key, b.key AS to_key, properties(r) AS props"
        ).fetchall()
        assert [(row["from_key"], row["to_key"]) for row in resolves] == [(IMAGE, DIGEST)]
        assert resolves[0]["props"]["join_key"] == "ImageTag.repository+tag -> ImageDigest.repository+tag"
        assert resolves[0]["props"]["join_value"] == f"{REPO}/{SHA}"
        _commits(mapper, graph)
        links = graph.db.execute(
            "MATCH (a:ImageDigest)-[r:BUILT_FROM_REVISION]->(b:Commit) "
            "RETURN a.key AS from_key, b.key AS to_key, properties(r) AS props"
        ).fetchall()
        assert [(row["from_key"], row["to_key"]) for row in links] == [(DIGEST, "demo/shop@" + SHA)]
        assert links[0]["props"]["join_key"] == "ImageDigest.revision_label -> Commit.sha"
        commit = graph.db.execute(
            f"MATCH (n:Commit) WHERE n.key = 'demo/shop@{SHA}' RETURN properties(n) AS p"
        ).fetchall()[0]["p"]
        # The linked node is PR #42's merge commit record: the digest's
        # revision label equals the PR #42 commit.
        assert commit["sha"] == SHA and commit["pr_number"] == "42"


def test_labels_that_are_not_fetched_full_shas_link_nothing():
    """The revision label is the image builder's claim. A v1.2.3, a short
    prefix, a foreign SHA or a label inherited from a base image creates no
    Commit node and no found path; only an exact full SHA of a fetched commit
    links (case and surrounding space normalised)."""
    mapping = load_mappings(ROOT / "mappings")
    foreign = "d7251a3710932f0d375b4a5628d0a9d9572fd6b0"
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping)
        fetched = _commits(mapper, graph)
        assert "demo/shop@" + SHA in fetched
        for index, (tag, label) in enumerate([
            ("v1.2.3", "v1.2.3"),
            ("abc1234", "abc1234"),
            ("foreign", foreign),
            ("inherited", "b5a2c4d6e8f0a1b2c3d4e5f6a7b8c9d0e1f2a3b4"),
            ("padded", f"  {SHA.upper()}  "),
        ]):
            mapper.map_call(
                "registry", "get_image_info",
                _info("sha256:" + str(index + 3) * 64, tag, label),
                call_id=f"info-{tag}", called_at="2026-11-15T11:21:00Z",
            )
        # Nothing was invented: the fetched commits are the only Commit nodes.
        assert sorted(graph.node_keys("Commit")) == sorted(fetched)
        links = graph.db.execute(
            "MATCH (a:ImageDigest)-[r:BUILT_FROM_REVISION]->(b:Commit) "
            "RETURN a.key AS from_key, b.key AS to_key"
        ).fetchall()
        # Only the normalised real SHA links; the claim never names a commit.
        assert [(row["from_key"], row["to_key"]) for row in links] == [
            ("sha256:" + "7" * 64, "demo/shop@" + SHA),
        ]
        tool = GraphPathTool(graph, mapper)
        for digest in ("sha256:" + "3" * 64, "sha256:" + "5" * 64):
            answer = tool(start=f"ImageDigest:{digest}", end_type="Commit")
            assert not answer["found"]


def test_v_tag_image_reaches_the_commit_only_through_the_image_digest():
    """The chain this mapping exists for: with a release tag (not a SHA) the
    convention join cannot fire, so Alert -> Pod -> ImageTag -> ImageDigest ->
    Commit is the only route to the build commit."""
    mapping = load_mappings(ROOT / "mappings")
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping)
        mapper.map_call("kubernetes", "pods_get", POD_BLUE,
                        call_id="pods", called_at="2026-11-15T11:20:00Z")
        mapper.map_call("grafana", "alerting_rules_read", ALERT_BLUE,
                        call_id="alert", called_at="2026-11-15T11:20:01Z")
        mapper.map_call(
            "registry", "list_image_tags",
            [{"repository": REPO, "tag": TAG_V}],
            call_id="tags", called_at="2026-11-15T11:20:02Z",
        )
        mapper.map_call("registry", "get_image_info", _info(DIGEST_V, TAG_V, SHA),
                        call_id="info", called_at="2026-11-15T11:20:03Z")
        _commits(mapper, graph)
        # The "tag = commit SHA" convention does not apply to v1.4.2.
        assert graph.db.execute(
            "MATCH (:ImageTag)-[r:BUILT_FROM]->(:Commit) RETURN r"
        ).fetchall() == []
        answer = GraphPathTool(graph, mapper)(
            start=f"Alert:{ALERT_V}", end_type="Commit",
            question="Which commit built the checkout image?",
        )
        assert answer["found"]
        assert [node["type"] for node in answer["nodes"]] == [
            "Alert", "Pod", "ImageTag", "ImageDigest", "Commit",
        ]
        assert answer["nodes"][2]["key"] == f"{REPO}:{TAG_V}"
        assert answer["nodes"][3]["key"] == DIGEST_V
        assert answer["nodes"][4]["key"] == "demo/shop@" + SHA
        assert [edge["type"] for edge in answer["edges"]] == [
            "FIRED_ON", "RUNS_IMAGE", "RESOLVES_TO", "BUILT_FROM_REVISION",
        ]
        for edge in answer["edges"]:
            assert edge["calls"]


def test_truncation_note_is_not_a_tag_record():
    # A capped list appends a {repository, note} record; without a tag it maps
    # to no ImageTag node.
    mapping = load_mappings(ROOT / "mappings")
    with SessionGraph() as graph:
        Mapper(graph, mapping).map_call(
            "registry", "list_image_tags",
            [{"repository": REPO, "tag": TAG_V},
             {"repository": REPO, "note": "showing 1 of 2 tags; raise limit (max 1000)"}],
            call_id="tags", called_at="2026-11-15T11:20:02Z",
        )
        assert graph.node_keys("ImageTag") == [f"{REPO}:{TAG_V}"]


@pytest.fixture
def registry_runtime(tmp_path):
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump({
        "mappings": str(ROOT / "mappings"),
        "repository": "demo/shop",
        "upstreams": {
            name: {"prefix": name, "command": [
                sys.executable, "-m", "karto.stubs.fixtures", name,
            ]}
            for name in ("github", "kubernetes", "grafana", "registry")
        },
    }))
    runtime = build_runtime(config, evidence_root=tmp_path / "evidence")
    yield runtime
    runtime.close()


def test_checkout_image_resolves_to_its_digest_and_the_pr_42_commit(registry_runtime):
    """The synthetic checkout case: the SHA-tagged image resolves to its
    manifest digest, whose revision label links to PR #42's merge commit once
    GitHub has produced it."""
    runtime = registry_runtime

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool("grafana_alerting_rules_read", {
                "operation": "get", "rule_uid": "checkout-high-5xx",
            })
            await client.call_tool("registry_list_image_tags", {"repository": REPO})
            await client.call_tool("registry_get_image_info", {"repository": REPO, "tag": SHA})
            resolved = (await client.call_tool("graph_path", {
                "start": f"Alert:{ALERT}", "end_type": "ImageDigest",
                "question": "Which image digest is the failing checkout running?",
            })).data
            assert resolved["found"]
            assert [node["type"] for node in resolved["nodes"]] == [
                "Alert", "Pod", "ImageTag", "ImageDigest",
            ]
            assert resolved["nodes"][3]["key"] == DIGEST
            assert resolved["nodes"][3]["props"]["revision_label"] == SHA
            # The GitHub record for PR #42's merge commit merges into the
            # label-named Commit node: the revision label equals the PR #42
            # commit.
            await client.call_tool("github_pull_request_read", {
                "method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42,
            })
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            lineage = (await client.call_tool("graph_path", {
                "start": f"ImageDigest:{DIGEST}", "end_type": "PullRequest",
            })).data
            assert lineage["found"]
            assert [node["type"] for node in lineage["nodes"]] == [
                "ImageDigest", "Commit", "PullRequest",
            ]
            assert lineage["nodes"][1]["key"] == "demo/shop@" + SHA
            assert lineage["nodes"][2]["key"] == "demo/shop#42"
            scope = (await client.call_tool("fix_scope", {})).data
            return scope

    scope = asyncio.run(scenario())
    roles = {node["type"]: node["role"] for node in scope["nodes"]}
    # Declared types are evidence only: context, never a fix candidate.
    assert roles["ImageDigest"] == "context"
    assert roles["Commit"] == "commit"
    assert not any(read["server"] == "registry" for read in scope["allowed_reads"])


# -- drill bug #4: Pod image ref derives ImageTag.repository ---------------

DRILL_SHA = "5d72f4f5d56731458b37b859ba19e1bfcaa5ba95"
DRILL_IMAGE = f"registry.alter.lab/mcgp-demo/checkout:{DRILL_SHA}"
DRILL_DIGEST = "sha256:bd3701c9576f7fb53d3ffffab5b72bdcf0fcd74b39bec4d0226c349497a5293f"


def _drill_pod(image: str = DRILL_IMAGE) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "checkout-c5d468fff-6r27l",
            "namespace": "mcgp-demo",
            "uid": "c3c38774-06d7-4652-ae36-8f9ca54d4f8b",
        },
        "spec": {"containers": [{"name": "checkout", "image": image}]},
        "status": {
            "startTime": "2026-11-19T12:00:11Z",
            "containerStatuses": [{
                "name": "checkout",
                "image": image,
                "restartCount": 2,
                "state": {"running": {"startedAt": "2026-11-19T12:00:11Z"}},
            }],
        },
    }


@pytest.mark.parametrize("tool_name,wrap", [
    ("pods_get", lambda pod: pod),
    ("pods_list", lambda pod: [pod]),
    ("pods_list_in_namespace", lambda pod: [pod]),
])
def test_pod_image_derives_repository_so_get_image_info_alone_joins(tool_name, wrap):
    mapping = load_mappings(ROOT / "mappings")
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping, registries={"registry": "registry.alter.lab"})
        mapper.map_call(
            "kubernetes", tool_name, wrap(_drill_pod()),
            call_id="pod-1", called_at="2026-11-19T17:28:16Z",
        )
        mapper.map_call(
            "registry", "get_image_info",
            {
                "repository": "mcgp-demo/checkout",
                "tag": DRILL_SHA,
                "digest": DRILL_DIGEST,
                "media_type": "application/vnd.oci.image.manifest.v1+json",
                "created": "2026-11-17T12:25:14Z",
                "labels": {"org.opencontainers.image.revision": DRILL_SHA},
            },
            call_id="info-1", called_at="2026-11-19T17:28:20Z",
        )
        tag_props = graph.db.execute(
            "MATCH (n:ImageTag {key: $k}) RETURN properties(n) AS p",
            {"k": DRILL_IMAGE},
        ).fetchall()[0]["p"]
        assert tag_props["repository"] == "registry.alter.lab/mcgp-demo/checkout"
        assert tag_props["tag"] == DRILL_SHA

        resolves = graph.db.execute(
            "MATCH (a:ImageTag)-[r:RESOLVES_TO]->(b:ImageDigest) "
            "RETURN a.key AS from_key, b.key AS to_key, properties(r) AS props"
        ).fetchall()
        assert [(r["from_key"], r["to_key"]) for r in resolves] == [(DRILL_IMAGE, DRILL_DIGEST)]
        assert resolves[0]["props"]["join_value"] == f"registry.alter.lab/mcgp-demo/checkout/{DRILL_SHA}"
        stats = mapper.join_stats()["ImageTag.repository+tag -> ImageDigest.repository+tag"]
        assert stats == {"matched": 1, "dangling": 0}

        answer = GraphPathTool(graph, mapper)(
            start="Pod:mcgp-demo/checkout-c5d468fff-6r27l",
            end_type="ImageDigest",
        )
        assert answer["found"]
        assert [n["type"] for n in answer["nodes"]] == ["Pod", "ImageTag", "ImageDigest"]
        assert answer["nodes"][2]["key"] == DRILL_DIGEST


@pytest.mark.parametrize("image,expected_repo,expected_tag", [
    (DRILL_IMAGE, "registry.alter.lab/mcgp-demo/checkout", DRILL_SHA),
    (f"registry.alter.lab/mcgp-demo/checkout@{DRILL_DIGEST}", "registry.alter.lab/mcgp-demo/checkout", DRILL_DIGEST),
    (f"registry.alter.lab/mcgp-demo/checkout:v1.4.2@{DRILL_DIGEST}", "registry.alter.lab/mcgp-demo/checkout", DRILL_DIGEST),
    ("localhost:5000/mcgp-demo/checkout:v1", "localhost:5000/mcgp-demo/checkout", "v1"),
    ("registry.alter.lab:5000/mcgp-demo/checkout:v1", "registry.alter.lab:5000/mcgp-demo/checkout", "v1"),
    ("mcgp-demo/checkout:v1", "docker.io/mcgp-demo/checkout", "v1"),
    (f"python:3.15.2-slim@{DRILL_DIGEST}", "docker.io/library/python", DRILL_DIGEST),
    (f"ghcr.io/demo/shop-checkout:{SHA}", "ghcr.io/demo/shop-checkout", SHA),
])
def test_pod_image_repository_parsing_handles_tags_digests_and_ports(
    image, expected_repo, expected_tag
):
    mapping = load_mappings(ROOT / "mappings")
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping)
        mapper.map_call(
            "kubernetes", "pods_get", _drill_pod(image),
            call_id="pod-1", called_at="2026-11-19T17:28:16Z",
        )
        separator = "@" if expected_tag.startswith("sha256:") else ":"
        rows = graph.db.execute(
            "MATCH (n:ImageTag {key: $k}) RETURN properties(n) AS p",
            {"k": f"{expected_repo}{separator}{expected_tag}"},
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["p"]["repository"] == expected_repo
        assert rows[0]["p"]["tag"] == expected_tag


def test_fixture_pods_list_and_get_image_info_join_without_list_image_tags():
    """The synthetic checkout fixtures also join when get_image_info is called
    without list_image_tags."""
    mapping = load_mappings(ROOT / "mappings")
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping)
        mapper.map_call(
            "kubernetes", "pods_list",
            parse_payload(_fixture("kubernetes/pods_list.json")["content"][0]["text"]),
            call_id="pods", called_at="2026-11-15T10:20:00Z",
        )
        mapper.map_call(
            "registry", "get_image_info",
            _fixture("registry/get_image_info.json")["structuredContent"],
            call_id="info", called_at="2026-11-15T10:21:01Z",
        )
        resolves = graph.db.execute(
            "MATCH (a:ImageTag)-[r:RESOLVES_TO]->(b:ImageDigest) "
            "RETURN a.key AS from_key, b.key AS to_key"
        ).fetchall()
        assert [(r["from_key"], r["to_key"]) for r in resolves] == [(IMAGE, DIGEST)]


def _pod_named(name: str, image: str, namespace: str = "mcgp-demo") -> dict:
    pod = _drill_pod(image)
    pod["metadata"]["name"] = name
    pod["metadata"]["namespace"] = namespace
    pod["metadata"]["uid"] = f"uid-{namespace}-{name}"
    return pod


def _digest_info(repository: str, tag: str, digest: str) -> dict:
    return {
        "repository": repository,
        "tag": tag,
        "digest": digest,
        "media_type": "application/vnd.oci.image.manifest.v1+json",
        "created": "2026-11-17T12:25:14Z",
        "labels": {},
    }


@pytest.mark.parametrize("pod_image,info_repo,configured_registry", [
    # Different registry hosts (explicit response).
    ("registry-a.example/team/app:v1", "registry-b.example/team/app", None),
    # Different registry hosts (relative response attributed to registry B).
    ("registry-a.example/team/app:v1", "team/app", "registry-b.example"),
    # Same host, different ports (explicit and relative).
    ("registry-a.example:5000/team/app:v1", "registry-a.example:5001/team/app", None),
    ("registry-a.example:5000/team/app:v1", "team/app", "registry-a.example:5001"),
    # Relative response with no configured registry must not guess or join.
    ("registry-a.example/team/app:v1", "team/app", None),
    ("team/app:v1", "team/app", None),
    # Configured registry disagrees with explicit host in response -> fail closed.
    ("registry-b.example/team/app:v1", "registry-b.example/team/app", "registry-a.example"),
])
def test_cross_registry_or_unattributed_images_never_join(
    pod_image, info_repo, configured_registry
):
    mapping = load_mappings(ROOT / "mappings")
    digest_b = "sha256:" + "b" * 64
    registries = {"registry": configured_registry} if configured_registry else {}
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping, registries=registries)
        mapper.map_call(
            "kubernetes", "pods_get", _pod_named("pod-a", pod_image),
            call_id="pod-a", called_at="2026-11-19T17:28:16Z",
        )
        mapper.map_call(
            "registry", "get_image_info", _digest_info(info_repo, "v1", digest_b),
            call_id="info-b", called_at="2026-11-19T17:28:20Z",
        )
        resolves = graph.db.execute(
            "MATCH (a:ImageTag)-[r:RESOLVES_TO]->(b:ImageDigest) RETURN r"
        ).fetchall()
        assert resolves == []
        answer = GraphPathTool(graph, mapper)(
            start="Pod:mcgp-demo/pod-a", end_type="ImageDigest"
        )
        assert not answer["found"]


def test_two_pods_sharing_bare_tag_across_registries_do_not_cross_link():
    """Fetching both Pods running the same bare tag on different registries
    must keep distinct ImageTag nodes so Pod A never links to Registry B's
    digest or to Pod B."""
    mapping = load_mappings(ROOT / "mappings")
    digest_b = "sha256:" + "b" * 64
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping, registries={"registry": "registry-b.example"})
        mapper.map_call(
            "kubernetes", "pods_list",
            [
                _pod_named("pod-a", "registry-a.example/team/app:v1"),
                _pod_named("pod-b", "registry-b.example/team/app:v1"),
            ],
            call_id="pods", called_at="2026-11-19T17:28:16Z",
        )
        mapper.map_call(
            "registry", "get_image_info", _digest_info("team/app", "v1", digest_b),
            call_id="info-b", called_at="2026-11-19T17:28:20Z",
        )
        assert sorted(graph.node_keys("ImageTag")) == [
            "registry-a.example/team/app:v1",
            "registry-b.example/team/app:v1",
        ]
        tool = GraphPathTool(graph, mapper)
        # Pod B links to Registry B's digest.
        b_path = tool(start="Pod:mcgp-demo/pod-b", end_type="ImageDigest")
        assert b_path["found"]
        assert b_path["nodes"][-1]["key"] == digest_b
        # Pod A must NOT reach Registry B's digest or Pod B.
        assert not tool(start="Pod:mcgp-demo/pod-a", end_type="ImageDigest")["found"]
        assert not tool(start="Pod:mcgp-demo/pod-a", end="Pod:mcgp-demo/pod-b")["found"]


@pytest.mark.parametrize("pod_image,info_repo,configured_registry", [
    ("python:3.15", "library/python", "docker.io"),
    ("python:3.15", "docker.io/library/python", None),
    ("library/python:3.15", "python", "https://registry-1.docker.io"),
    ("docker.io/python:3.15", "library/python", "docker.io"),
    ("docker.io/library/python:3.15", "python", "docker.io"),
    ("index.docker.io/library/python:3.15", "docker.io/library/python", None),
    ("registry-1.docker.io/python:3.15", "library/python", "docker.io"),
])
def test_docker_hub_implicit_library_canonicalizes_end_to_end(
    pod_image, info_repo, configured_registry
):
    mapping = load_mappings(ROOT / "mappings")
    digest_py = "sha256:" + "9" * 64
    registries = {"registry": configured_registry} if configured_registry else {}
    with SessionGraph() as graph:
        mapper = Mapper(graph, mapping, registries=registries)
        mapper.map_call(
            "kubernetes", "pods_get", _pod_named("py-pod", pod_image),
            call_id="pod-1", called_at="2026-11-19T17:28:16Z",
        )
        mapper.map_call(
            "kubernetes", "pods_get",
            _pod_named("other-pod", "registry.alter.lab/python:3.15"),
            call_id="pod-2", called_at="2026-11-19T17:28:17Z",
        )
        mapper.map_call(
            "registry", "get_image_info", _digest_info(info_repo, "3.15", digest_py),
            call_id="info-1", called_at="2026-11-19T17:28:20Z",
        )
        tool = GraphPathTool(graph, mapper)
        py_path = tool(start="Pod:mcgp-demo/py-pod", end_type="ImageDigest")
        assert py_path["found"]
        assert py_path["nodes"][1]["key"] == "docker.io/library/python:3.15"
        assert py_path["nodes"][2]["key"] == digest_py
        # Non-Docker-Hub host/python:3.15 must NOT join Docker Hub's library/python.
        assert not tool(start="Pod:mcgp-demo/other-pod", end_type="ImageDigest")["found"]


@pytest.mark.parametrize("gateway", [False, True])
@pytest.mark.parametrize("registry_url,host", [
    ("https://registry.alter.lab", "registry.alter.lab"),
    ("https://registry.alter.lab:443", "registry.alter.lab:443"),
    ("http://localhost:5000", "localhost:5000"),
])
def test_configured_registry_survives_settings_store_and_runtime(tmp_path, gateway, registry_url, host):
    from dataclasses import replace

    from karto.config import ProxyRuntime, load_settings
    from karto.store import open_store

    upstream = {"url": "https://registry-mcp.alter.lab/mcp"}
    if gateway:
        upstream.update(kind="gateway", routes=[{
            "prefix": "registry_", "server": "registry", "registry": registry_url,
        }])
    else:
        upstream["registry"] = registry_url
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump({
        "mappings": str(ROOT / "mappings"),
        "evidence_root": str(tmp_path / "evidence"),
        "upstreams": {"agentgateway" if gateway else "registry": upstream},
    }))
    settings = load_settings(config)
    store = open_store(tmp_path / "settings")
    store.seed(settings.upstreams)
    store.close()
    store = open_store(tmp_path / "settings")
    restored = replace(settings, upstreams=store.enabled_upstreams())
    store.close()
    runtime = ProxyRuntime(restored)
    try:
        runtime.mapper.map_call(
            "kubernetes", "pods_get", _pod_named("pod", f"{host}/team/app:v1"),
            call_id="pod", called_at="2026-11-19T17:28:16Z",
        )
        runtime.mapper.map_call(
            "registry", "get_image_info", _digest_info("team/app", "v1", DIGEST),
            call_id="info", called_at="2026-11-19T17:28:20Z",
        )
        path = runtime.graph.shortest_path("Pod", "mcgp-demo/pod", end_label="ImageDigest")
        assert path.node_keys == ["mcgp-demo/pod", f"{host}/team/app:v1", DIGEST]
    finally:
        runtime.close()


@pytest.mark.parametrize("tool", ["get_image_info", "list_image_tags"])
def test_unattributed_response_cannot_reuse_a_previous_repository_or_forge_one(tool):
    with SessionGraph() as graph:
        mapper = Mapper.from_directory(graph, ROOT / "mappings")
        mapper.map_call(
            "registry", "get_image_info",
            _digest_info("registry-a.example/team/app", "v0", DIGEST),
            call_id="known", called_at="2026-11-19T17:28:15Z",
        )
        mapper.map_call(
            "kubernetes", "pods_get", _pod_named("pod-a", "registry-a.example/team/app:v1"),
            call_id="pod", called_at="2026-11-19T17:28:16Z",
        )
        record = {**_digest_info("team/app", "v1", DIGEST), "@registry": "registry-a.example"}
        mapper.map_call(
            "registry", tool, [record] if tool == "list_image_tags" else record,
            call_id="unknown", called_at="2026-11-19T17:28:20Z",
        )
        assert not graph.shortest_path("Pod", "mcgp-demo/pod-a", end_label="ImageDigest").found


@pytest.mark.parametrize("other_registry", [None, "registry-b.example"])
def test_routes_to_one_logical_registry_reject_conflicting_attribution(tmp_path, other_registry):
    from karto.config import load_settings

    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump({
        "mappings": str(ROOT / "mappings"),
        "upstreams": {"gateway": {
            "kind": "gateway", "url": "https://gateway.example/mcp",
            "routes": [
                {"names": ["tags"], "server": "registry", "registry": "registry-a.example"},
                {"names": ["info"], "server": "registry", "registry": other_registry},
            ],
        }},
    }))
    with pytest.raises(ValueError, match="same registry"):
        load_settings(config)
