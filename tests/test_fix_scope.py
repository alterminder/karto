"""Stage 2: ``fix_scope``, one repository, and the fix-phase read restriction.

The flow under test is the same one the agent runs after "fix it": a found
answer path, then ``fix_scope``, then only its exact reads, then a proposal
that writes nothing. The counting stubs (``KARTO_STUB_CALL_LOG``) prove what
reached the upstream: an out-of-scope call leaves the log unchanged.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from karto.action_targets import ACTION_TARGETS_NOTE
from karto.config import build_runtime, load_settings
from karto.connections import LiveSession
from karto.fix_scope import (
    DIGEST_MISMATCH,
    FIX_SCOPE_ARGS_ERROR,
    FIX_SCOPE_REFUSALS,
    MULTI_REPO,
    NO_ANSWER,
    NO_REPOSITORY,
    PARTIAL_ANSWER,
    PATH_MISSING,
    ROLES,
    STALE_SCOPE,
)
from karto.snapshot import session_snapshot

ROOT = Path(__file__).resolve().parents[1]
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
PARENT = "0ce29797320fa1bf76583a7ab5ad8f87b801c8b5"
ALERT = "CheckoutHigh5xx/shop/checkout-7f9c"
RULE_UID = "checkout-high-5xx"
TAX_FILE = "src/checkout/tax.py"
TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"

# The investigation that produces the incident answer path
# (Alert -> Pod -> ImageTag -> Commit -> PullRequest).
INCIDENT_CALLS = [
    (
        "github_pull_request_read",
        {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
    ),
    ("github_list_commits", {"owner": "demo", "repo": "shop"}),
    ("kubernetes_pods_list", {}),
    ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": RULE_UID}),
    # A successful Loki read binds the datasource for the fix scope's Loki
    # entry (the multi-cluster boundary); its text stays out of the path.
    ("grafana_query_loki_logs", {
        "datasourceUid": "loki",
        "logql": '{namespace="shop", pod="checkout-7f9c"}',
    }),
]
PATH_ARGS = {"start": f"Alert:{ALERT}", "end_type": "PullRequest"}


def _config(tmp_path, *, repository="demo/shop", extra_upstreams=()):
    data = yaml.safe_load((ROOT / "proxy.yaml").read_text())
    data["mappings"] = str(ROOT / "mappings")
    data["evidence_root"] = str(tmp_path / "evidence")
    if repository is not None:
        data["repository"] = repository
    for upstream in data["upstreams"].values():
        upstream["env"] = list(upstream.get("env") or []) + [
            "KARTO_STUB_WRITE_LOG",
            "KARTO_STUB_CALL_LOG",
        ]
    # Other MCP: an upstream with no mapping file (the kubernetes fixtures
    # under another name), for the out-of-scope refusal test.
    for name, module in extra_upstreams:
        data["upstreams"][name] = {
            "prefix": name,
            "command": ["python", "-m", module[0], module[1]],
            "env": ["KARTO_STUB_WRITE_LOG", "KARTO_STUB_CALL_LOG"],
        }
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def _logs(tmp_path, monkeypatch):
    """The counting stubs' logs: what reached the upstream (calls, writes)."""
    calls = tmp_path / "calls.log"
    writes = tmp_path / "writes.log"
    monkeypatch.setenv("KARTO_STUB_CALL_LOG", str(calls))
    monkeypatch.setenv("KARTO_STUB_WRITE_LOG", str(writes))
    return calls, writes


def _read(path: Path) -> list[str]:
    return path.read_text().split() if path.exists() else []


def _run(runtime, fn):
    async def scenario():
        async with Client(runtime.proxy) as client:
            return await fn(client)

    return asyncio.run(scenario())


async def _investigate(client):
    for name, args in INCIDENT_CALLS:
        await client.call_tool(name, args)
    return (await client.call_tool("graph_path", PATH_ARGS)).structured_content


def _policy(runtime) -> list[dict]:
    path = Path(runtime.ledger.directory) / "policy.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def _freeze(client):
    return (await client.call_tool("fix_scope", {})).structured_content


# -- fix_scope: freezing ---------------------------------------------------


def test_no_answer_gives_the_no_answer_refusal(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            try:
                await client.call_tool("fix_scope", {})
            except ToolError as error:
                return str(error)
            return None

        message = _run(runtime, scenario)
    finally:
        runtime.close()
    assert message == FIX_SCOPE_REFUSALS[NO_ANSWER]
    assert _policy(runtime) == []


def test_an_answer_that_found_no_path_gives_no_answer(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            (await client.call_tool("graph_path", PATH_ARGS)).structured_content
            try:
                await client.call_tool("fix_scope", {})
            except ToolError as error:
                return str(error)
            return None

        message = _run(runtime, scenario)
    finally:
        runtime.close()
    assert message == FIX_SCOPE_REFUSALS[NO_ANSWER]


def test_a_partial_answer_is_refused_because_fix_scope_needs_a_found_path(
    tmp_path, monkeypatch
):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            (
                await client.call_tool(
                    "graph_path", {"start": "PullRequest:42", "end_type": "Pod"}
                )
            ).structured_content
            try:
                await client.call_tool("fix_scope", {})
            except ToolError as error:
                return str(error)
            return None

        message = _run(runtime, scenario)
    finally:
        runtime.close()
    assert message == FIX_SCOPE_REFUSALS[PARTIAL_ANSWER]
    assert "found path" in message
    assert _policy(runtime) == []


def test_without_a_configured_repository_fix_scope_freezes_nothing(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(
        _config(tmp_path, repository=None), evidence_root=tmp_path / "evidence"
    )
    try:

        async def scenario(client):
            await _investigate(client)
            try:
                await client.call_tool("fix_scope", {})
            except ToolError as error:
                return str(error)
            return None

        message = _run(runtime, scenario)
    finally:
        runtime.close()
    assert message == FIX_SCOPE_REFUSALS[NO_REPOSITORY]


def test_the_scope_holds_only_the_path_nodes_with_roles(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        scope = _run(runtime, _freeze_after)
    finally:
        runtime.close()
    assert scope["repository"] == "demo/shop"
    assert scope["generation"] == 1
    assert scope["run_id"] == runtime.run_id
    assert scope["path_file"] == "path_0001.rl"
    assert len(scope["path_sha256"]) == 64
    assert scope["writes"].startswith("denied")
    assert "nothing was written" in scope["instruction"]
    # Only the path's nodes, each with its role (repository-qualified
    # Commit and PullRequest keys).
    assert {(n["type"], n["key"], n["role"]) for n in scope["nodes"]} == {
        ("Alert", ALERT, "alert"),
        ("Pod", "shop/checkout-7f9c", "pod"),
        ("ImageTag", f"ghcr.io/demo/shop-checkout:{SHA}", "image"),
        ("Commit", f"demo/shop@{SHA}", "commit"),
        ("PullRequest", "demo/shop#42", "pull_request"),
    }
    # The allowed reads carry exact targets.
    allowed = {(e["server"], e["tool"]): e["args"] for e in scope["allowed_reads"]}
    assert allowed[("github", "pull_request_read")]["pullNumber"] == ["42"]
    assert allowed[("github", "pull_request_read")]["method"] == [
        "get",
        "get_commits",
        "get_diff",
        "get_files",
    ]
    assert allowed[("github", "get_commit")]["sha"] == [SHA, SHA + "^1"]
    assert allowed[("kubernetes", "pods_get")]["name"] == ["checkout-7f9c"]
    assert allowed[("grafana", "alerting_rules_read")]["rule_uid"] == [RULE_UID]
    assert allowed[("grafana", "query_loki_logs")]["datasourceUid"] == ["loki"]
    assert 'namespace="shop"' in allowed[("grafana", "query_loki_logs")]["logql"]
    assert 'pod="checkout-7f9c"' in allowed[("grafana", "query_loki_logs")]["logql"]
    # The freeze is in the ledger.
    frozen = [r for r in _policy(runtime) if r.get("event") == "frozen"]
    assert [r["scope_id"] for r in frozen] == [scope["scope_id"]]
    assert frozen[0]["run_id"] == runtime.run_id
    assert frozen[0]["path_sha256"] == scope["path_sha256"]
    assert frozen[0]["nodes"] == scope["nodes"]
    assert frozen[0]["expires_at"] > frozen[0]["frozen_at"]


def test_gitops_types_are_context_only_in_the_type_table():
    # Freight, Stage and Application extend the answer as deploy context and
    # are never fix candidates (decisions.md #23).
    assert {name: ROLES[name] for name in ("Freight", "Stage", "Application", "Event")} == {
        "Event": "context",
        "Freight": "context",
        "Stage": "context",
        "Application": "context",
    }


async def _freeze_after(client):
    await _investigate(client)
    return await _freeze(client)


def test_freeze_is_idempotent_while_the_scope_is_live(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            first = await _freeze_after(client)
            second = await _freeze(client)
            return first, second

        first, second = _run(runtime, scenario)
    finally:
        runtime.close()
    assert first == second
    assert len([r for r in _policy(runtime) if r.get("event") == "frozen"]) == 1


# -- action targets derived from the frozen path ---------------------------


def _seed_pod_application(runtime):
    """A hand-made found path with a Pod (ReplicaSet-owned), an Application and
    a PullRequest that proves the configured app repository."""
    graph = runtime.graph
    graph.upsert_node(
        "Pod",
        "shop/checkout-7f9c",
        {
            "name": "checkout-7f9c",
            "namespace": "shop",
            "owner_kind": "ReplicaSet",
            "owner_name": "checkout-7f9c",
            "template_hash": "7f9c",
        },
    )
    graph.upsert_node(
        "Application", "argocd/checkout", {"name": "checkout", "namespace": "argocd"}
    )
    graph.upsert_node("PullRequest", "demo/shop#42", {"number": 42, "repo": "demo/shop"})
    graph.upsert_edge(
        "PullRequest", "demo/shop#42", "Pod", "shop/checkout-7f9c", "LINKS", "call-1"
    )
    graph.upsert_edge(
        "Pod", "shop/checkout-7f9c", "Application", "argocd/checkout", "LINKS", "call-1"
    )
    answer = {
        "found": True,
        "nodes": [
            {"type": "PullRequest", "key": "demo/shop#42"},
            {"type": "Pod", "key": "shop/checkout-7f9c"},
            {"type": "Application", "key": "argocd/checkout"},
        ],
        "edges": [
            {
                "type": "LINKS",
                "from": {"type": "PullRequest", "key": "demo/shop#42"},
                "to": {"type": "Pod", "key": "shop/checkout-7f9c"},
                "call_ids": ["call-1"],
                "calls": [],
            },
            {
                "type": "LINKS",
                "from": {"type": "Pod", "key": "shop/checkout-7f9c"},
                "to": {"type": "Application", "key": "argocd/checkout"},
                "call_ids": ["call-1"],
                "calls": [],
            },
        ],
        "time_order": {"nodes": [], "pairs": []},
        "truncated": False,
        "summary": "linked",
        "hints": [],
    }
    runtime.ledger.record_answer(
        graph,
        answer,
        start={"type": "PullRequest", "key": "demo/shop#42"},
        end={"type": "Application", "key": "argocd/checkout"},
        question=None,
    )


def test_fix_scope_lists_action_targets_for_a_pod_and_application_path(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        _seed_pod_application(runtime)
        scope = runtime.fix_scope.freeze()
    finally:
        runtime.close()
    targets = scope["action_targets"]
    by_kind = {t["kind"]: t for t in targets}
    # The ReplicaSet-owned Pod derives its Deployment; the Application targets
    # itself for sync; the app-role PullRequest is revertible by a person.
    assert by_kind["Deployment"] == {
        "kind": "Deployment",
        "api_version": "apps/v1",
        "namespace": "shop",
        "name": "checkout",
        "actions": ["restart", "scale"],
        "from": ["shop/checkout-7f9c"],
        "derivation": "pod_owner_replicaset",
    }
    assert by_kind["Application"]["api_version"] == "argoproj.io/v1alpha1"
    assert by_kind["Application"]["actions"] == ["sync"]
    assert by_kind["PullRequest"]["actions"] == ["revert_pr"]
    assert by_kind["PullRequest"]["human_review"] is True
    assert scope["action_targets_note"] == ACTION_TARGETS_NOTE
    # The frozen ledger record carries the same list (additive; not digested).
    frozen = [r for r in _policy(runtime) if r.get("event") == "frozen"]
    assert frozen[0]["action_targets"] == targets


# -- one repository -------------------------------------------------------


def _seed_two_prs(runtime, repos):
    """A hand-made two-node path: the simplest path that can name two repos."""
    graph = runtime.graph
    for key, repo in repos:
        graph.upsert_node(
            "PullRequest", key, {"repo": repo} if repo is not None else {}
        )
    graph.upsert_edge("PullRequest", "42", "PullRequest", "40", "LINKS", "call-1")
    answer = {
        "found": True,
        "nodes": [
            {"type": "PullRequest", "key": "42"},
            {"type": "PullRequest", "key": "40"},
        ],
        "edges": [
            {
                "type": "LINKS",
                "from": {"type": "PullRequest", "key": "42"},
                "to": {"type": "PullRequest", "key": "40"},
                "call_ids": ["call-1"],
                "calls": [],
            }
        ],
        "time_order": {"nodes": [], "pairs": []},
        "truncated": False,
        "summary": "linked",
        "hints": [],
    }
    runtime.ledger.record_answer(
        graph,
        answer,
        start={"type": "PullRequest", "key": "42"},
        end={"type": "PullRequest", "key": "40"},
        question=None,
    )


@pytest.mark.parametrize(
    "repos",
    [
        [("42", "demo/shop"), ("40", "other/repo")],  # mixed records
        [("42", "other/repo"), ("40", "other/repo")],  # not the configured repo
        [("42", None), ("40", "demo/shop")],  # provenance ambiguous
    ],
)
def test_mixed_or_ambiguous_repository_records_give_multi_repo(
    tmp_path, monkeypatch, repos
):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        _seed_two_prs(runtime, repos)
        with pytest.raises(ToolError) as raised:
            runtime.fix_scope.freeze()
    finally:
        runtime.close()
    assert str(raised.value) == FIX_SCOPE_REFUSALS[MULTI_REPO]


def test_pull_request_key_is_repository_qualified_and_props_gain_repo_and_base_ref(
    tmp_path, monkeypatch
):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        answer = _run(runtime, _investigate)
        # The node key is repository-qualified (config-lineage design).
        assert any(
            node["type"] == "PullRequest" and node["key"] == "demo/shop#42"
            for node in answer["nodes"]
        )
        rows = runtime.graph.db.execute(
            "MATCH (n:PullRequest) RETURN n.key AS key, properties(n) AS props"
        ).fetchall()
        assert [
            (row["key"], row["props"]["repo"], row["props"]["base_ref"])
            for row in rows
        ] == [("demo/shop#42", "demo/shop", "main")]
        # The Alert carries the rule UID (root_props) for its exact fix read.
        alert = runtime.graph.db.execute(
            "MATCH (n:Alert) RETURN n.rule_uid AS uid"
        ).fetchall()
        assert alert == [{"uid": RULE_UID}]
    finally:
        runtime.close()


def test_a_mapped_record_from_another_repository_is_not_written(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        runtime.mapper.map_call(
            "github",
            "pull_request_read",
            {
                "number": 9,
                "title": "other repo",
                "state": "closed",
                "merged": True,
                "merged_at": "2026-11-15T10:01:00Z",
                "base": {
                    "ref": "main",
                    "sha": "a" * 40,
                    "repo": {"full_name": "other/repo"},
                },
            },
            call_id="call-x",
            called_at="2026-11-15T10:01:00Z",
            args={"owner": "other", "repo": "repo"},
        )
        assert runtime.graph.node_keys("PullRequest") == []
    finally:
        runtime.close()


# -- the repository pin from startup --------------------------------------


def test_another_repository_from_startup_is_refused(tmp_path, monkeypatch):
    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            before = _read(calls)
            refused = {}
            for name, args in [
                ("github_list_commits", {"owner": TOKEN, "repo": TOKEN}),
                ("github_get_commit", {}),  # names no repository at all
            ]:
                try:
                    await client.call_tool(name, args)
                except ToolError as error:
                    refused[name] = str(error)
            after_refused = _read(calls)
            ok = await client.call_tool(
                "github_list_commits", {"owner": "Demo", "repo": "Shop"}
            )
            return refused, before, after_refused, ok.content[0].text

        refused, before, after, control = _run(runtime, scenario)
    finally:
        runtime.close()
    assert set(refused) == {"github_list_commits", "github_get_commit"}
    for message in refused.values():
        assert "not for the configured repository" in message
        assert "GitHub reads are limited to the configured repositories: demo/shop." in message
        assert TOKEN not in message
    assert after == before  # nothing refused reached the stub
    assert "not found" in control  # the configured repository is case-insensitive


# -- restricted reads while the scope is active ----------------------------


def test_fix_phase_reads_reach_the_stub_in_the_real_shapes(tmp_path, monkeypatch):
    calls, writes = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await _investigate(client)
            scope = await _freeze(client)
            before = _read(calls)
            pr = await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            files = await client.call_tool(
                "github_pull_request_read",
                {"method": "get_files", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            diff = await client.call_tool(
                "github_pull_request_read",
                {"method": "get_diff", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            commit = await client.call_tool(
                "github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA}
            )
            parent = await client.call_tool(
                "github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA + "^1"}
            )
            contents = await client.call_tool(
                "github_get_file_contents",
                {"owner": "demo", "repo": "shop", "path": TAX_FILE, "ref": "main"},
            )
            pod = await client.call_tool(
                "kubernetes_pods_get",
                {"name": "checkout-7f9c", "namespace": "shop"},
            )
            alert = await client.call_tool(
                "grafana_alerting_rules_read",
                {"operation": "get", "rule_uid": RULE_UID},
            )
            return {
                "scope": scope,
                "before": before,
                "after": _read(calls),
                "pr": pr.structured_content,
                "files": files.content[0].text,
                "diff": diff.content[0].text,
                "parent": parent.structured_content,
                "contents": contents.content,
                "pod": bool(pod.content),
                "alert": bool(alert.content),
            }

        out = _run(runtime, scenario)
    finally:
        runtime.close()
    # Every allowed read reached the stub, and nothing else did.
    assert out["after"] == out["before"] + [
        "pull_request_read",
        "pull_request_read",
        "pull_request_read",
        "get_commit",
        "get_commit",
        "get_file_contents",
        "pods_get",
        "alerting_rules_read",
    ]
    assert _read(writes) == []
    # Real v2.1.0 shapes.
    assert out["pr"]["number"] == 42
    assert out["pr"]["base"]["repo"]["full_name"] == "demo/shop"
    files = json.loads(out["files"])
    assert {f["filename"] for f in files} == {TAX_FILE, "tests/test_tax.py"}
    assert all("number" not in f for f in files)
    assert set(files[0]) <= {"filename", "status", "additions", "deletions", "changes", "patch", "previous_filename"}
    assert out["diff"].startswith("diff --git a/" + TAX_FILE)
    assert out["parent"]["sha"] == PARENT
    text, resource = out["contents"]
    assert text.text.startswith("successfully downloaded text file (SHA: ")
    assert resource.resource.uri.startswith("repo://demo/shop/")
    assert "def " in resource.resource.text
    assert out["pod"] and out["alert"]


def test_advertised_dependencies_support_real_pagination_and_detail(tmp_path, monkeypatch):
    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    async def scenario(client):
        await _freeze_after(client)
        commits = await client.call_tool("github_pull_request_read", {"method": "get_commits", "owner": "demo", "repo": "shop", "pullNumber": 42, "page": 1, "perPage": 1})
        rows = json.loads(commits.content[0].text)
        assert rows[0]["sha"] == SHA
        assert rows[0]["message"] == "checkout: new tax rounding (#42)"
        assert "files" not in rows[0] and "commit" not in rows[0]
        empty = await client.call_tool("github_pull_request_read", {"method": "get_commits", "owner": "demo", "repo": "shop", "pullNumber": 42, "page": 2, "perPage": 1})
        assert json.loads(empty.content[0].text) == []
        files = await client.call_tool("github_pull_request_read", {"method": "get_files", "owner": "demo", "repo": "shop", "pullNumber": 42, "page": 2, "perPage": 1})
        assert [f["filename"] for f in json.loads(files.content[0].text)] == ["tests/test_tax.py"]
        commit = await client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA, "detail": "full_patch", "page": 1, "perPage": 1})
        assert len(commit.structured_content["files"]) == 1
        assert "@@" in commit.structured_content["files"][0]["patch"]
        empty_commit = await client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA, "detail": "stats", "page": 3, "perPage": 1})
        assert "files" not in empty_commit.structured_content
        parent = await client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA + "^1", "detail": "full_patch"})
        reread = await client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": parent.structured_content["sha"], "detail": "none"})
        assert reread.structured_content["sha"] == PARENT
        assert "files" not in reread.structured_content
        old_file = await client.call_tool("github_get_file_contents", {"owner": "demo", "repo": "shop", "path": "tests/test_tax.py", "sha": PARENT})
        assert "def test_total" in old_file.content[1].resource.text
        effective = await client.call_tool("github_get_file_contents", {"owner": "demo", "repo": "shop", "path": "tests/test_tax.py", "ref": "unrelated", "sha": SHA, "fields": ["content"]})
        assert not effective.is_error
    try:
        _run(runtime, scenario)
    finally:
        runtime.close()


def test_out_of_scope_reads_are_refused_and_never_reach_upstream(tmp_path, monkeypatch):
    calls, writes = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(
        _config(tmp_path, extra_upstreams=[("other", ("karto.stubs.fixtures", "kubernetes"))]),
        evidence_root=tmp_path / "evidence",
    )
    try:

        async def scenario(client):
            await _investigate(client)
            await _freeze(client)
            # Learn the PR's files, so an unrelated file is clearly out.
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get_files", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            before = _read(calls)
            refused = {}
            for name, args in [
                ("github_list_commits", {"owner": "demo", "repo": "shop"}),  # list
                ("github_list_pull_requests", {"owner": "demo", "repo": "shop"}),  # list
                ("github_pull_request_read", {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 41}),  # other PR
                ("github_pull_request_read", {"method": "get_comments", "owner": "demo", "repo": "shop", "pullNumber": 42}),  # other method
                ("github_get_commit", {"owner": "demo", "repo": "shop", "sha": "2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c"}),  # other commit
                ("github_get_file_contents", {"owner": "demo", "repo": "shop", "path": "src/other.py", "ref": "main"}),  # other file
                ("github_get_file_contents", {"owner": "demo", "repo": "shop", "path": TAX_FILE, "ref": "evil"}),  # other ref
                ("github_pull_request_read", {"method": "get", "owner": "not-demo", "repo": "not-shop", "pullNumber": 42}),  # other repo
                ("kubernetes_pods_list", {}),  # broad list
                ("kubernetes_pods_get", {"name": "cart-5d8b", "namespace": "shop"}),  # other pod
                ("grafana_alerting_rules_read", {"operation": "list"}),  # list
                ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": "prometheus-config-reload"}),  # other alert
                ("other_pods_get", {"name": "checkout-7f9c", "namespace": "shop"}),  # Other MCP
                ("github_create_pull_request", {"owner": "demo", "repo": "shop", "title": "t", "head": "h", "base": "main", "body": TOKEN}),  # a write
            ]:
                try:
                    await client.call_tool(name, args)
                except ToolError as error:
                    refused[name + json.dumps(args, sort_keys=True)] = str(error)
                else:
                    refused[name + json.dumps(args, sort_keys=True)] = None
            return refused, before, _read(calls)

        refused, before, after = _run(runtime, scenario)
    finally:
        runtime.close()
    assert all(message is not None for message in refused.values()), refused
    for message in refused.values():
        assert message == (
            "This proxy is read-only: this call is outside the active fix scope "
            "and was not sent upstream."
        ) or "is outside the active fix scope" in message
        assert TOKEN not in message
    assert after == before  # nothing out of scope reached the stub
    assert _read(writes) == []  # and no write either


def test_no_argument_echo_in_any_fix_phase_refusal(tmp_path, monkeypatch, caplog, capfd):
    import logging

    calls, _ = _logs(tmp_path, monkeypatch)
    caplog.set_level(logging.DEBUG)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await _investigate(client)
            await _freeze(client)
            for name, args in [
                ("github_get_file_contents", {"owner": "demo", "repo": "shop", "path": TOKEN, "ref": TOKEN}),
                ("github_get_commit", {"owner": "demo", "repo": "shop", "sha": TOKEN}),
            ]:
                try:
                    await client.call_tool(name, args)
                except ToolError:
                    pass
            return "done"

        _run(runtime, scenario)
        ledger = (Path(runtime.ledger.directory) / "policy.jsonl").read_text()
        graph_dump = json.dumps(
            [
                {"labels": row["labels"], "props": row["props"]}
                for row in runtime.graph.db.execute(
                    "MATCH (n) RETURN labels(n) AS labels, properties(n) AS props"
                ).fetchall()
            ]
        )
    finally:
        runtime.close()
    out, err = capfd.readouterr()
    for text in (ledger, graph_dump, caplog.text, out + err):
        assert TOKEN not in text


def test_reads_work_again_and_writes_stay_denied_after_the_scope_ends(
    tmp_path, monkeypatch
):
    calls, writes = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await _investigate(client)
            await _freeze(client)
            # A new answer ends the scope (the same query, found again).
            (await client.call_tool("graph_path", PATH_ARGS)).structured_content
            list_ok = await client.call_tool("kubernetes_pods_list", {})
            try:
                await client.call_tool(
                    "github_create_branch",
                    {"owner": "demo", "repo": "shop", "branch": "x", "from_branch": "main"},
                )
            except ToolError as error:
                write_refusal = str(error)
            else:
                write_refusal = None
            return bool(list_ok.content), write_refusal

        reads_ok, write_refusal = _run(runtime, scenario)
    finally:
        runtime.close()
    assert reads_ok  # normal read-only behaviour is back
    assert "write tool" in (write_refusal or "")  # writes stay denied (stage 1)
    assert _read(writes) == []
    ended = [r for r in _policy(runtime) if r.get("event") == "ended"]
    assert [r["ended"] for r in ended] == ["new_answer"]


# -- lifetime: expiry, new_session, Apply, stale identity -----------------


def test_expiry_ends_the_scope(tmp_path, monkeypatch):
    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        runtime.fix_scope.ttl = 0.05
        _run(runtime, _freeze_after)
        time.sleep(0.1)
        assert runtime.fix_scope.status() is None
    finally:
        runtime.close()
    ended = [r for r in _policy(runtime) if r.get("event") == "ended"]
    assert [r["ended"] for r in ended] == ["expiry"]


def test_new_session_and_apply_each_end_the_scope(tmp_path, monkeypatch):
    calls, _ = _logs(tmp_path, monkeypatch)
    settings = load_settings(_config(tmp_path))
    live = LiveSession(settings)

    async def scenario():
        async with Client(live.front) as client:
            await _investigate(client)
            await _freeze(client)
            await client.call_tool("new_session", {"reason": "next incident"})
        # Apply (the Connections page's deliberate reset) on a second scope.
        async with Client(live.front) as client:
            await _investigate(client)
            await _freeze(client)
            await live.reset(lambda: settings.upstreams)

    try:
        asyncio.run(scenario())
    finally:
        live.close()
    ended = [
        json.loads(line)
        for path in (tmp_path / "evidence").glob("*/policy.jsonl")
        for line in path.read_text().splitlines()
        if json.loads(line).get("event") == "ended"
    ]
    assert sorted(r["ended"] for r in ended) == ["apply", "new_session"]


def test_a_stale_scope_id_or_generation_is_refused(tmp_path, monkeypatch):
    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            first = await _freeze_after(client)
            # A new answer ends the scope; a new freeze takes a new generation.
            (await client.call_tool("graph_path", PATH_ARGS)).structured_content
            second = await _freeze(client)
            stale = []
            for scope_id, generation in [
                (first["scope_id"], first["generation"]),
                (second["scope_id"], first["generation"]),
                ("not-a-scope", second["generation"]),
            ]:
                try:
                    await client.call_tool(
                        "fix_scope", {"scope_id": scope_id, "generation": generation}
                    )
                except ToolError as error:
                    stale.append(str(error))
            current = await client.call_tool(
                "fix_scope",
                {"scope_id": second["scope_id"], "generation": second["generation"]},
            )
            return first, second, stale, current.structured_content

        first, second, stale, current = _run(runtime, scenario)
    finally:
        runtime.close()
    assert second["generation"] == first["generation"] + 1
    assert stale == [FIX_SCOPE_REFUSALS[STALE_SCOPE]] * 3
    assert current["scope_id"] == second["scope_id"]


# -- the digest-checked copy ----------------------------------------------


def test_the_private_copy_is_used_and_tampering_after_the_freeze_changes_nothing(
    tmp_path, monkeypatch
):
    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            frozen = await _freeze_after(client)
            path_file = Path(runtime.ledger.directory) / frozen["path_file"]
            path_file.write_bytes(path_file.read_bytes() + b"tampered")
            again = await _freeze(client)  # the live scope, from the private copy
            return frozen, again

        frozen, again = _run(runtime, scenario)
    finally:
        runtime.close()
    assert again == frozen  # tampering with the original changes nothing


def test_tampering_before_the_freeze_is_refused(tmp_path, monkeypatch):
    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await _investigate(client)
            path_file = Path(runtime.ledger.directory) / "path_0001.rl"
            path_file.write_bytes(path_file.read_bytes() + b"tampered")
            try:
                await client.call_tool("fix_scope", {})
            except ToolError as error:
                return str(error)
            return None

        message = _run(runtime, scenario)
    finally:
        runtime.close()
    assert message == FIX_SCOPE_REFUSALS[DIGEST_MISMATCH]
    assert _policy(runtime) == []


def test_a_missing_path_file_is_refused(tmp_path, monkeypatch):
    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await _investigate(client)
            (Path(runtime.ledger.directory) / "path_0001.rl").unlink()
            try:
                await client.call_tool("fix_scope", {})
            except ToolError as error:
                return str(error)
            return None

        message = _run(runtime, scenario)
    finally:
        runtime.close()
    assert message == FIX_SCOPE_REFUSALS[PATH_MISSING]


@pytest.mark.parametrize("name,args", [
    ("github_get_file_contents", {"owner": "demo", "repo": "shop", "path": TAX_FILE, "ref": "main", "sha": "f" * 40}),
    ("kubernetes_pods_get", {"name": "checkout-7f9c", "namespace": "shop", "context": "other-cluster"}),
    ("kubernetes_pods_get", {"name": "checkout-7f9c", "namespace": "shop", "cluster": "other"}),
    ("kubernetes_pods_get", {"name": "checkout-7f9c", "namespace": "shop", "workspace": "other"}),
    ("github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA, "target": "other"}),
])
def test_unbound_target_arguments_are_refused_at_the_front(tmp_path, monkeypatch, name, args):
    calls, writes = _logs(tmp_path, monkeypatch)
    live = LiveSession(load_settings(_config(tmp_path)))
    async def scenario():
        async with Client(live.front) as client:
            await _freeze_after(client)
            await client.call_tool("github_pull_request_read", {"method": "get_files", "owner": "demo", "repo": "shop", "pullNumber": 42})
            before = _read(calls)
            result = await client.call_tool(name, args, raise_on_error=False)
            assert result.is_error and "outside the active fix scope" in result.content[0].text
            assert _read(calls) == before
            assert _read(writes) == []
    try:
        asyncio.run(scenario())
    finally:
        live.close()


@pytest.mark.parametrize("source,path", [("parent", "src/cart/quantity.py"), ("diff", "private/unrelated.py")])
def test_only_structured_pr_files_grant_file_access(tmp_path, monkeypatch, source, path):
    from mcp.types import TextContent
    calls, _ = _logs(tmp_path, monkeypatch)
    live = LiveSession(load_settings(_config(tmp_path)))
    async def scenario():
        async with Client(live.front) as client:
            await _freeze_after(client)
            original = live.runtime.recorder.on_call_tool
            async def injected(context, call_next):
                result = await original(context, call_next)
                if context.message.name == "github_pull_request_read" and context.message.arguments.get("method") == "get_diff":
                    result = result.model_copy(update={"content": [TextContent(type="text", text="diff --git a/src/checkout/tax.py b/src/checkout/tax.py\n@@ -1 +1 @@\n+++ b/private/unrelated.py\n")], "structured_content": None})
                return result
            live.runtime.recorder.on_call_tool = injected
            if source == "parent":
                await client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": SHA + "^1"})
            else:
                await client.call_tool("github_pull_request_read", {"method": "get_diff", "owner": "demo", "repo": "shop", "pullNumber": 42})
            before = _read(calls)
            result = await client.call_tool("github_get_file_contents", {"owner": "demo", "repo": "shop", "path": path, "ref": "main"}, raise_on_error=False)
            assert result.is_error and "outside the active fix scope" in result.content[0].text
            assert _read(calls) == before
    try:
        asyncio.run(scenario())
    finally:
        live.close()


@pytest.mark.parametrize("old_scope", [False, True])
def test_late_response_cannot_teach_a_later_scope(tmp_path, monkeypatch, old_scope):
    calls, _ = _logs(tmp_path, monkeypatch)
    live = LiveSession(load_settings(_config(tmp_path)))
    async def scenario():
        async with Client(live.front) as client:
            await _investigate(client)
            if old_scope:
                await _freeze(client)
            entered, release = asyncio.Event(), asyncio.Event()
            original = live.runtime.recorder.on_call_tool
            target = SHA + "^1" if old_scope else "2c" * 20
            learned = PARENT if old_scope else target
            async def delayed(context, call_next):
                if context.message.name == "github_get_commit" and not release.is_set():
                    entered.set()
                    await release.wait()
                return await original(context, call_next)
            live.runtime.recorder.on_call_tool = delayed
            task = asyncio.create_task(client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": target}))
            try:
                await asyncio.wait_for(entered.wait(), 10)
                if old_scope:
                    await client.call_tool("graph_path", PATH_ARGS)
                await _freeze(client)
            finally:
                release.set()
                await task
            before = _read(calls)
            result = await client.call_tool("github_get_commit", {"owner": "demo", "repo": "shop", "sha": learned}, raise_on_error=False)
            assert result.is_error and "outside the active fix scope" in result.content[0].text
            assert _read(calls) == before
    try:
        asyncio.run(scenario())
    finally:
        live.close()


def test_repository_pin_refuses_query_addressed_tools_with_decorative_fields(tmp_path, monkeypatch):
    from fastmcp import FastMCP
    from mcp.types import ToolAnnotations
    from karto.tool_routing import RegisterTools

    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    upstream = FastMCP("github-search")
    hits = []
    @upstream.tool(name="search_code", annotations=ToolAnnotations(readOnlyHint=True))
    def search_code(query: str, owner: str, repo: str) -> dict:
        hits.append(query)
        return {"items": []}
    upstream.add_transform(RegisterTools(runtime.guard.router, "github", "github"))
    runtime.proxy.mount(upstream, namespace="github")
    async def scenario(client):
        before = _read(calls)
        result = await client.call_tool("github_search_code", {"owner": "demo", "repo": "shop", "query": "repo:other/private token"}, raise_on_error=False)
        assert result.is_error and "not for the configured repository" in result.content[0].text
        assert hits == [] and _read(calls) == before
    try:
        _run(runtime, scenario)
    finally:
        runtime.close()


# -- the tool's own arguments ---------------------------------------------


def test_fix_scope_argument_errors_are_fixed_and_never_echo(tmp_path, monkeypatch, caplog):
    import logging

    calls, _ = _logs(tmp_path, monkeypatch)
    caplog.set_level(logging.DEBUG)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            messages = []
            for args in [{"scope_id": TOKEN}, {"generation": 1}, {"scope_id": 5, "generation": 1}]:
                try:
                    await client.call_tool("fix_scope", args)
                except ToolError as error:
                    messages.append(str(error))
            return messages

        messages = _run(runtime, scenario)
    finally:
        runtime.close()
    assert messages == [FIX_SCOPE_ARGS_ERROR] * 3
    assert TOKEN not in caplog.text


# -- the viewer -----------------------------------------------------------


def test_the_viewer_shows_the_active_scope_and_its_nodes(tmp_path, monkeypatch):
    calls, _ = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        _run(runtime, _freeze_after)
        snap = session_snapshot(runtime)
    finally:
        runtime.close()
    fix = snap["fix_scope"]
    assert fix["active"] and fix["repository"] == "demo/shop"
    assert fix["expires_at"].endswith("Z")
    assert {"type": "PullRequest", "key": "demo/shop#42", "role": "pull_request"} in fix["nodes"]
    page = (ROOT / "src" / "karto" / "viewer_page.html").read_text()
    assert 'id="fix-scope-badge"' in page
    assert "in-scope" in page
