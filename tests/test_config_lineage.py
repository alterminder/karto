"""Config-change lineage (docs/config-lineage-design.md) end to end.

Repository-qualified identities (Commit "owner/repo@sha", PullRequest
"owner/repo#number"), the Application.sync_revision -> config Commit ->
PullRequest chain, the repository roles in config and fix_scope, the
migration (old short keys, old v1 ledger runs), foreign repositories
refused, and the frozen evaluation unchanged.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from karto.config import build_runtime, load_settings
from karto.fix_scope import FixScopeManager
from karto.graph import SessionGraph
from karto.graph_tools import GraphPathTool
from karto.ledger import EvidenceLedger
from karto.mapper import Mapper, MappingSet, load_mappings
from karto.redact import redact

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
MAPPINGS = load_mappings(ROOT / "mappings")
CALL_TIME = "2026-11-17T12:00:00Z"

CONFIG_SHA = "b291db73e00a2d3d87993faf0a899d1f254ae390"  # the Application sync revision
APP_SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"  # the PR #42 merge commit
# demo/shop is the fixtures' app repository; alterminder/homelab is the config
# repository the Application's spec.source.repoURL names.
REPOS = {"demo/shop": "app", "alterminder/homelab": "config"}
CONFIG_COMMIT_KEY = "alterminder/homelab@" + CONFIG_SHA
CONFIG_PR_KEY = "alterminder/homelab#17"
APP_COMMIT_KEY = "demo/shop@" + APP_SHA
APP_PR_KEY = "demo/shop#42"

POD = {
    "apiVersion": "v1",
    "kind": "Pod",
    "metadata": {
        "name": "checkout-6d7f8",
        "namespace": "mcgp-demo",
        "uid": "b1a4c3d2-0000-4000-8000-000000000001",
    },
    "spec": {"containers": [{"image": f"registry.alter.lab/mcgp-demo/checkout:{APP_SHA}"}]},
    "status": {"startTime": "2026-11-17T10:12:00Z"},
}


def _fixture(relative):
    return json.loads((FIXTURES / relative).read_text(encoding="utf-8"))


def _structured(relative):
    return _fixture(relative)["structuredContent"]


def _map_config_lineage(mapper):
    """The Application fixture (sync revision b291db73...), the config commit
    and PR in alterminder/homelab, and the app chain in demo/shop."""
    mapper.map_call(
        "kubernetes", "resources_get",
        redact(copy.deepcopy(_structured("kubernetes/resources_get_application.json"))),
        call_id="app-1", called_at=CALL_TIME,
    )
    mapper.map_call(
        "github", "get_commit", redact(copy.deepcopy(_structured("github/get_commit_config.json"))),
        call_id="cfg-c", called_at=CALL_TIME,
        args={"owner": "alterminder", "repo": "homelab", "sha": CONFIG_SHA},
    )
    mapper.map_call(
        "github", "pull_request_read",
        redact(copy.deepcopy(_structured("github/pull_request_read_17_config.json"))),
        call_id="cfg-p", called_at=CALL_TIME,
        args={"method": "get", "owner": "alterminder", "repo": "homelab", "pullNumber": 17},
    )
    mapper.map_call(
        "github", "get_commit", redact(copy.deepcopy(_structured("github/get_commit.json"))),
        call_id="app-c", called_at=CALL_TIME,
        args={"owner": "demo", "repo": "shop", "sha": APP_SHA},
    )
    mapper.map_call(
        "github", "pull_request_read",
        redact(copy.deepcopy(_structured("github/pull_request_read_42.json"))),
        call_id="app-p", called_at=CALL_TIME,
        args={"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
    )
    mapper.map_call(
        "kubernetes", "pods_get", redact(copy.deepcopy(POD)),
        call_id="pod-1", called_at=CALL_TIME,
    )


def _edges(graph, rel):
    return {
        (row["a"], row["b"])
        for row in graph.db.execute(
            f"MATCH (a)-[r:`{rel}`]->(b) RETURN a.key AS a, b.key AS b"
        ).fetchall()
    }


# -- both repositories, qualified keys and the lineage joins ----------------


def test_sync_revision_follows_into_the_config_repository():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS, repositories=REPOS)
        _map_config_lineage(mapper)

        # Repository-qualified identities from the call's owner/repo.
        assert graph.node_keys("Commit") == sorted([CONFIG_COMMIT_KEY, APP_COMMIT_KEY])
        assert graph.node_keys("PullRequest") == sorted([CONFIG_PR_KEY, APP_PR_KEY])

        # Application -> Commit (exact full SHA in the config repository) ->
        # PullRequest (same repository), and the app chain unchanged.
        assert _edges(graph, "SYNCED_FROM") == {
            ("argocd/mcgp-demo", CONFIG_COMMIT_KEY)
        }
        assert _edges(graph, "MERGED_VIA") == {
            (CONFIG_COMMIT_KEY, CONFIG_PR_KEY),
            (APP_COMMIT_KEY, APP_PR_KEY),
        }
        assert _edges(graph, "BUILT_FROM") == {(f"registry.alter.lab/mcgp-demo/checkout:{APP_SHA}", APP_COMMIT_KEY)}

        answer = GraphPathTool(graph, mapper)(
            start="Application:argocd/mcgp-demo",
            end="PullRequest:alterminder/homelab#17",
            question="What changed in config before the OOM?",
        )
        assert answer["found"]
        assert [n["type"] for n in answer["nodes"]] == [
            "Application", "Commit", "PullRequest",
        ]


def test_sync_join_never_matches_outside_config_repositories():
    # The Application's repository is app-role here: no sync link at all.
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS, repositories={"alterminder/homelab": "app"})
        mapper.map_call(
            "kubernetes", "resources_get",
            redact(copy.deepcopy(_structured("kubernetes/resources_get_application.json"))),
            call_id="app-1", called_at=CALL_TIME,
        )
        mapper.map_call(
            "github", "get_commit", redact(copy.deepcopy(_structured("github/get_commit_config.json"))),
            call_id="cfg-c", called_at=CALL_TIME,
            args={"owner": "alterminder", "repo": "homelab", "sha": CONFIG_SHA},
        )
        assert _edges(graph, "SYNCED_FROM") == set()


def test_image_tag_join_never_matches_a_config_repository_commit():
    # Coordinator note (c): the SHA join stays SHA-only but matches app-role
    # commits only; a config-repository commit is never an image's build.
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS, repositories=REPOS)
        mapper.map_call(
            "github", "get_commit", redact(copy.deepcopy(_structured("github/get_commit_config.json"))),
            call_id="cfg-c", called_at=CALL_TIME,
            args={"owner": "alterminder", "repo": "homelab", "sha": CONFIG_SHA},
        )
        pod = copy.deepcopy(POD)
        pod["spec"]["containers"][0]["image"] = f"registry.alter.lab/mcgp-demo/checkout:{CONFIG_SHA}"
        mapper.map_call("kubernetes", "pods_get", redact(pod), call_id="pod-1", called_at=CALL_TIME)
        assert _edges(graph, "BUILT_FROM") == set()
        # The app commit with the pod's tag does link.
        mapper.map_call(
            "github", "get_commit", redact(copy.deepcopy(_structured("github/get_commit.json"))),
            call_id="app-c", called_at=CALL_TIME,
            args={"owner": "demo", "repo": "shop", "sha": APP_SHA},
        )
        pod = copy.deepcopy(POD)
        mapper.map_call("kubernetes", "pods_get", redact(pod), call_id="pod-2", called_at=CALL_TIME)
        assert _edges(graph, "BUILT_FROM") == {(f"registry.alter.lab/mcgp-demo/checkout:{APP_SHA}", APP_COMMIT_KEY)}


# -- migration -------------------------------------------------------------


def test_old_short_keys_resolve_as_unique_candidates():
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS, repositories=REPOS)
        _map_config_lineage(mapper)
        tool = GraphPathTool(graph, mapper)
        answer = tool(start="PullRequest:42", end_type="Pod")
        assert answer["found"]
        assert answer["nodes"][0]["key"] == APP_PR_KEY
        answer = tool(start="Commit:" + CONFIG_SHA, end_type="PullRequest")
        assert answer["found"]
        assert answer["nodes"][0]["key"] == CONFIG_COMMIT_KEY

        # Two repositories with PR #42: the short key is ambiguous and stays
        # unresolved; the hint lists both candidates.
        mapper.map_call(
            "github", "pull_request_read",
            {"number": 42, "title": "config twin", "state": "closed", "merged": True,
             "merged_at": "2026-11-16T20:57:00Z",
             "base": {"ref": "main", "sha": "a" * 40, "repo": {"full_name": "alterminder/homelab"}}},
            call_id="cfg-p2", called_at=CALL_TIME,
            args={"method": "get", "owner": "alterminder", "repo": "homelab", "pullNumber": 42},
        )
        answer = tool(start="PullRequest:42", end_type="Pod")
        assert not answer["found"]
        candidates = answer["hints"][0]["candidates"]
        # The needle-matching candidates come first; the hint lists every
        # PullRequest key fetched.
        assert candidates[:2] == [
            f"PullRequest:{APP_PR_KEY}",
            "PullRequest:alterminder/homelab#42",
        ] or set(candidates[:2]) == {
            f"PullRequest:{APP_PR_KEY}",
            "PullRequest:alterminder/homelab#42",
        }
        assert f"PullRequest:{CONFIG_PR_KEY}" in candidates


def test_a_version_1_run_dir_stays_readable_and_verifies(tmp_path):
    # Coordinator note (a): a pre-migration run (schema_version 1, short
    # keys) keeps verifying and showing in the Incidents tab.
    from karto.handoff import verify_evidence
    from karto.incidents import list_incidents, read_incident

    run_id = "0" * 32
    run = tmp_path / run_id
    run.mkdir()
    shutil.copyfile(FIXTURES.parent / "samples" / "answers.jsonl", run / "answers.jsonl")
    shutil.copyfile(FIXTURES.parent / "samples" / "incident_path.rl", run / "path_0002.rl")
    record = json.loads((run / "answers.jsonl").read_text().splitlines()[0])
    assert record["schema_version"] == 1
    assert record["path_subgraph_file"] == "path_0002.rl"

    assert verify_evidence(run / "answers.jsonl") == 0
    detail = read_incident(tmp_path, run_id)
    assert detail["answers"][0]["verification"] == "verified"
    assert detail["answers"][0]["snapshot"]["last_answer"]["nodes"][0]["key"] == (
        "CheckoutHigh5xx/shop/checkout-7f9c"
    )
    assert list_incidents(tmp_path)["incidents"][0]["run_id"] == run_id


# -- foreign repositories refused, mismatch dropped -------------------------


def test_foreign_repositories_are_refused_and_results_mismatching_the_call_are_dropped(tmp_path):
    config = tmp_path / "proxy.yaml"
    config.write_text(yaml.safe_dump({
        "mappings": str(ROOT / "mappings"),
        "repositories": [
            {"name": "alterminder/mcgp-demo", "role": "app"},
            {"name": "alterminder/homelab", "role": "config"},
        ],
        "upstreams": {"github": {"prefix": "github", "command": [
            sys.executable, "-m", "karto.stubs.fixtures", "github",
        ]}},
    }), encoding="utf-8")
    runtime = build_runtime(config, evidence_root=tmp_path / "evidence")

    async def scenario():
        async with Client(runtime.proxy) as client:
            # One upstream: FastMCP exposes its tools without the prefix.
            with pytest.raises(ToolError) as raised:
                await client.call_tool(
                    "get_commit", {"owner": "other", "repo": "shop", "sha": APP_SHA}
                )
            # The config repository is read-only evidence and readable.
            ok = await client.call_tool(
                "get_commit",
                {"owner": "alterminder", "repo": "homelab", "sha": CONFIG_SHA},
            )
            return str(raised.value), ok

    try:
        message, ok = asyncio.run(scenario())
        assert "not for the configured repository" in message
        assert "alterminder/homelab" in message  # the message names the pin
        assert not ok.is_error

        # Mapper level: a call naming a foreign repository writes nothing...
        result = runtime.mapper.map_call(
            "github", "get_commit", redact(copy.deepcopy(_structured("github/get_commit.json"))),
            call_id="x1", called_at=CALL_TIME,
            args={"owner": "other", "repo": "shop", "sha": APP_SHA},
        )
        assert result.nodes == []
        # ...and a result naming another repository than its call is dropped
        # (fail closed). The call names a configured repository, so only the
        # base-repo agreement check can drop this record.
        pr = copy.deepcopy(_structured("github/pull_request_read_42.json"))
        pr["base"]["repo"]["full_name"] = "other/shop"
        result = runtime.mapper.map_call(
            "github", "pull_request_read", redact(pr),
            call_id="x2", called_at=CALL_TIME,
            args={"method": "get", "owner": "alterminder", "repo": "homelab", "pullNumber": 42},
        )
        assert result.nodes == []
    finally:
        runtime.close()


# -- fix_scope roles -------------------------------------------------------


def test_config_nodes_freeze_as_context_only(tmp_path):
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS, repositories=REPOS)
        ledger = EvidenceLedger(tmp_path, "run1")
        tool = GraphPathTool(graph, mapper, ledger)
        manager = FixScopeManager(
            mapper=mapper, ledger=ledger, run_id="run1", repositories=REPOS
        )
        _map_config_lineage(mapper)
        answer = tool(
            start="PullRequest:demo/shop#42",
            end="PullRequest:alterminder/homelab#17",
            question="what changed in config?",
        )
        assert answer["found"]
        scope = manager.freeze()

        roles = {(n["type"], n["key"]): n["role"] for n in scope["nodes"]}
        assert roles[("PullRequest", APP_PR_KEY)] == "pull_request"
        assert roles[("Commit", APP_COMMIT_KEY)] == "commit"
        # Config-repository nodes freeze as context-only, whatever their type.
        assert roles[("PullRequest", CONFIG_PR_KEY)] == "context"
        assert roles[("Commit", CONFIG_COMMIT_KEY)] == "context"
        assert scope["repository"] == "demo/shop"
        assert scope["config_note"]
        assert {c["key"] for c in scope["config_context"]} == {
            CONFIG_COMMIT_KEY, CONFIG_PR_KEY,
        }

        # No allowed read targets the config repository (v1).
        for entry in scope["allowed_reads"]:
            assert entry["args"].get("owner", ["demo"]) == ["demo"]
            assert entry["args"].get("repo", ["shop"]) == ["shop"]
        pull_numbers = {
            n
            for entry in scope["allowed_reads"]
            if entry["tool"] == "pull_request_read"
            for n in entry["args"]["pullNumber"]
        }
        assert pull_numbers == {"42"}  # the config PR number is not a target


# -- repository provenance and revision shape (review blockers 1 and 2) ------


def test_non_github_calls_supply_no_repository_provenance(tmp_path):
    # Review blocker 1: only the reviewed GitHub server's call arguments give
    # a record its repository. A mapping from another server producing Commit
    # records gets no repository, no qualified key and no join.
    (tmp_path / "things.yaml").write_text(
        "server: things\n"
        "tools:\n"
        "  get_thing:\n"
        "    each: \"$\"\n"
        "    node: Commit\n"
        "    key: sha\n"
        "    props:\n"
        "      sha: sha\n",
        encoding="utf-8",
    )
    things = load_mappings(tmp_path).servers["things"]
    mappings = MappingSet({**MAPPINGS.servers, "things": things}, dict(MAPPINGS.producers))
    with SessionGraph() as graph:
        mapper = Mapper(graph, mappings, repositories=REPOS)
        mapper.map_call(
            "kubernetes", "resources_get",
            redact(copy.deepcopy(_structured("kubernetes/resources_get_application.json"))),
            call_id="app-1", called_at=CALL_TIME,
        )
        result = mapper.map_call(
            "things", "get_thing", {"sha": CONFIG_SHA},
            call_id="t1", called_at=CALL_TIME,
            args={"owner": "alterminder", "repo": "homelab"},
        )
        assert result.nodes == []
        assert graph.node_keys("Commit") == []
        assert _edges(graph, "SYNCED_FROM") == set()


def _map_sync_records(mapper, revision, commit_sha):
    """The Application at ``revision`` and one config-repository commit with
    ``commit_sha`` — both sides of the SYNCED_FROM join, malformed together."""
    app = copy.deepcopy(_structured("kubernetes/resources_get_application.json"))
    app["status"]["sync"]["revision"] = revision
    mapper.map_call(
        "kubernetes", "resources_get", redact(app),
        call_id="app-1", called_at=CALL_TIME,
    )
    commit = copy.deepcopy(_structured("github/get_commit_config.json"))
    commit["sha"] = commit_sha
    mapper.map_call(
        "github", "get_commit", redact(commit),
        call_id="cfg-c", called_at=CALL_TIME,
        args={"owner": "alterminder", "repo": "homelab", "sha": commit_sha},
    )


@pytest.mark.parametrize("revision", [
    "b291db7",                                   # a short SHA
    "main",                                      # a branch name
    "v" + "a1" * 20,                             # a v-prefixed full SHA
    "b291db73e00a2d3d87993faf0a899d1f254ae3900",  # 41 hex
    "b291db73e00a2d3d87993faf0a899d1f254ae39g",   # 40 chars, not hex
])
def test_sync_join_requires_an_exact_full_sha(revision):
    # Review blocker 2: SYNCED_FROM matches an exact full SHA only, on both
    # sides of the join (a malformed upstream Commit response included).
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS, repositories=REPOS)
        _map_sync_records(mapper, revision, revision)
        assert _edges(graph, "SYNCED_FROM") == set()


def test_sync_join_accepts_full_shas_case_insensitively():
    # Case-normalised: an upper-case sync revision joins the lower-case
    # commit SHA.
    with SessionGraph() as graph:
        mapper = Mapper(graph, MAPPINGS, repositories=REPOS)
        _map_sync_records(mapper, CONFIG_SHA.upper(), CONFIG_SHA)
        assert _edges(graph, "SYNCED_FROM") == {("argocd/mcgp-demo", CONFIG_COMMIT_KEY)}


# -- the frozen evaluation is unchanged ------------------------------------


def test_frozen_evaluation_scoring_is_unchanged_by_key_qualification():
    # Coordinator note (b): the saved evaluation results must re-score
    # identically. There are no saved runs in this repository, so the two
    # invariants the scorer guarantees are pinned instead: the frozen
    # artifacts are byte-identical, and qualified answer forms normalise to
    # the same canonical nodes as the short forms.
    import importlib.util

    for name, digest in {
        "questions.yaml": "95c3d1c79c726673de98317329ee4c1efb28ad1ce7ed9e3f0ca416ae72f8f2be",
        "questions_large.yaml": "2b8d8fed829660e5031c01c5c517d07e0f8b006fe190cf1a1cd802018411219c",
        "true_links.json": "ef7870c243dcf2c3bea317c38bc530952319c16c6bf47b365815b13c0af71b74",
        "true_links_large.json": "fc7e51e3ec050b64c384f9342c4c37aa7fb8a8db1cec705735b4760a98d184a0",
        "aliases_small.json": "25e9b66a1298389d0a161a38ecf0cdfc1060c7c8352945045a6800d717cea25b",
        "aliases_large.json": "4a7c1df7c660f493c339996005c5ea5c52ab1ea91fc358975afd495240a0042f",
    }.items():
        assert hashlib.sha256((ROOT / "eval" / name).read_bytes()).hexdigest() == digest
    known = {"pullrequest:42", "commit:" + APP_SHA}
    aliases = {"commit:demo/shop@" + APP_SHA: "commit:" + APP_SHA}

    spec = importlib.util.spec_from_file_location(
        "eval_score", ROOT / "scripts" / "eval_score.py"
    )
    scorer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scorer)
    short = (
        '{"answer_endpoint": "PullRequest:42", '
        f'"links": [["Commit:{APP_SHA}", "PullRequest:42"]]}}'
    )
    qualified = (
        '{"answer_endpoint": "PullRequest:demo/shop#42", '
        f'"links": [["Commit:demo/shop@{APP_SHA}", "PullRequest:demo/shop#42"]]}}'
    )
    text = "```json\n{}\n```"
    short_parsed = scorer.parse_answer(text.format(short), known, aliases)
    qualified_parsed = scorer.parse_answer(text.format(qualified), known, aliases)
    assert qualified_parsed == short_parsed
    assert qualified_parsed[0] == "pullrequest:42"


# -- configuration ---------------------------------------------------------


def test_repositories_config_roles_and_the_repository_alias(tmp_path):
    def settings(data):
        path = tmp_path / "proxy.yaml"
        path.write_text(yaml.safe_dump({
            "mappings": str(ROOT / "mappings"), "upstreams": {
                "github": {"prefix": "github", "command": ["x"]},
            }, **data,
        }), encoding="utf-8")
        return load_settings(path)

    alias = settings({"repository": "Demo/Shop"})
    assert [(e.name, e.role) for e in alias.repositories] == [("demo/shop", "app")]
    both = settings({"repositories": [{"name": "demo/shop", "role": "app"}]})
    assert [(e.name, e.role) for e in both.repositories] == [("demo/shop", "app")]
    roles = settings({"repositories": [
        {"name": "demo/shop", "role": "app"},
        {"name": "alterminder/homelab", "role": "config"},
    ]})
    assert roles.repo_roles() == {
        "demo/shop": "app", "alterminder/homelab": "config",
    }
    assert roles.app_repository() == "demo/shop"
    with pytest.raises(ValueError, match="not both"):
        settings({"repository": "demo/shop",
                  "repositories": [{"name": "demo/shop", "role": "app"}]})
    with pytest.raises(ValueError, match="at most one app"):
        settings({"repositories": [
            {"name": "demo/shop", "role": "app"},
            {"name": "other/shop", "role": "app"},
        ]})
    with pytest.raises(ValueError, match="role"):
        settings({"repositories": [{"name": "demo/shop", "role": "evidence"}]})


# -- the scripted example --------------------------------------------------


def test_the_config_lineage_example_runs(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "config-lineage-example.py"),
         "--evidence-root", str(tmp_path)],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "mcgp-demo: lower checkout memory limit to 128Mi" in result.stdout
    assert (
        "Old short key Commit:" + CONFIG_SHA + " resolved to " + CONFIG_COMMIT_KEY
        in result.stdout
    )
    assert "Nothing was written" in result.stdout
