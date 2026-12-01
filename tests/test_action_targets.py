"""Action-target derivation (``action_targets.derive``): one pure function over
the frozen scope's node views. Each rule, its negative shapes, dedup and the
deterministic order. Nothing here touches the graph, the network or the ledger.
"""

from __future__ import annotations

from karto.action_targets import ACTION_TARGETS_NOTE, derive


def _pod(key, *, owner_kind=None, owner_name=None, template_hash=None, namespace="shop"):
    name = key.split("/", 1)[1]
    return {
        "type": "Pod",
        "key": key,
        "role": "pod",
        "props": {
            "name": name,
            "namespace": namespace,
            "owner_kind": owner_kind,
            "owner_name": owner_name,
            "template_hash": template_hash,
        },
    }


def _rs_pod(key="shop/checkout-7f9c-abc", deployment="checkout", hash_="7f9c"):
    return _pod(
        key,
        owner_kind="ReplicaSet",
        owner_name=f"{deployment}-{hash_}",
        template_hash=hash_,
    )


# -- Pod -> Deployment -------------------------------------------------------


def test_replicaset_owner_with_matching_hash_derives_the_deployment():
    targets = derive([_rs_pod()])
    assert targets == [
        {
            "kind": "Deployment",
            "api_version": "apps/v1",
            "namespace": "shop",
            "name": "checkout",
            "actions": ["restart", "scale"],
            "from": ["shop/checkout-7f9c-abc"],
            "derivation": "pod_owner_replicaset",
        }
    ]


def test_two_pods_of_one_deployment_dedup_with_both_keys_in_from():
    targets = derive(
        [_rs_pod("shop/checkout-7f9c-def"), _rs_pod("shop/checkout-7f9c-abc")]
    )
    assert len(targets) == 1
    assert targets[0]["kind"] == "Deployment" and targets[0]["name"] == "checkout"
    assert targets[0]["from"] == [
        "shop/checkout-7f9c-abc",
        "shop/checkout-7f9c-def",
    ]


def test_pods_of_different_deployments_stay_separate():
    targets = derive(
        [_rs_pod("shop/checkout-7f9c-abc", "checkout"), _rs_pod("shop/cart-5d8b-xyz", "cart", "5d8b")]
    )
    assert {(t["kind"], t["name"]) for t in targets} == {
        ("Deployment", "checkout"),
        ("Deployment", "cart"),
    }


# -- Pod: negative owner shapes (never guess a Deployment) -------------------


def test_statefulset_owner_is_recorded_unsupported():
    targets = derive([_pod("shop/db-0", owner_kind="StatefulSet", owner_name="db")])
    assert targets == [
        {
            "kind": "StatefulSet",
            "api_version": None,
            "namespace": "shop",
            "name": "db",
            "actions": [],
            "from": ["shop/db-0"],
            "derivation": "owner_not_supported",
        }
    ]


def test_daemonset_and_job_owners_are_unsupported():
    targets = derive(
        [
            _pod("shop/node-agent-x", owner_kind="DaemonSet", owner_name="node-agent"),
            _pod("shop/batch-job-x", owner_kind="Job", owner_name="batch-job"),
        ]
    )
    assert {(t["kind"], t["name"], tuple(t["actions"])) for t in targets} == {
        ("DaemonSet", "node-agent", ()),
        ("Job", "batch-job", ()),
    }
    assert all(t["derivation"] == "owner_not_supported" for t in targets)


def test_a_pod_with_no_owner_yields_no_target():
    assert derive([_pod("shop/lonely")]) == []
    assert derive([_pod("shop/lonely", owner_kind=None, owner_name=None)]) == []


def test_replicaset_owner_with_a_hash_mismatch_is_not_a_deployment():
    # owner_name does not end with -<template_hash>: never guess a Deployment.
    targets = derive(
        [_pod("shop/checkout-aaaa-x", owner_kind="ReplicaSet", owner_name="checkout-aaaa", template_hash="7f9c")]
    )
    assert targets[0]["kind"] == "ReplicaSet"
    assert targets[0]["name"] == "checkout-aaaa"
    assert targets[0]["actions"] == []
    assert targets[0]["derivation"] == "owner_not_supported"


def test_replicaset_owner_without_a_hash_is_not_a_deployment():
    targets = derive(
        [_pod("shop/checkout-7f9c-x", owner_kind="ReplicaSet", owner_name="checkout-7f9c", template_hash=None)]
    )
    assert targets[0]["kind"] == "ReplicaSet"
    assert targets[0]["actions"] == []
    assert targets[0]["derivation"] == "owner_not_supported"


# -- Application and Stage ---------------------------------------------------


def test_application_targets_itself_for_sync():
    node = {
        "type": "Application",
        "key": "argocd/checkout",
        "role": "context",
        "props": {"name": "checkout", "namespace": "argocd"},
    }
    assert derive([node]) == [
        {
            "kind": "Application",
            "api_version": "argoproj.io/v1alpha1",
            "namespace": "argocd",
            "name": "checkout",
            "actions": ["sync"],
            "from": ["argocd/checkout"],
            "derivation": "application_sync",
        }
    ]


def test_stage_targets_itself_for_promote_and_records_current_freight():
    node = {
        "type": "Stage",
        "key": "kargo/prod",
        "role": "context",
        "props": {"name": "prod", "namespace": "kargo", "freight": "freight-123"},
    }
    assert derive([node]) == [
        {
            "kind": "Stage",
            "api_version": "kargo.akuity.io/v1alpha1",
            "namespace": "kargo",
            "name": "prod",
            "actions": ["promote"],
            "from": ["kargo/prod"],
            "derivation": "stage_promote",
            "freight": "freight-123",
        }
    ]


def test_stage_without_freight_has_no_freight_field():
    node = {
        "type": "Stage",
        "key": "kargo/prod",
        "role": "context",
        "props": {"name": "prod", "namespace": "kargo"},
    }
    [target] = derive([node])
    assert target["actions"] == ["promote"]
    assert "freight" not in target


def test_identity_falls_back_to_the_key_when_props_lack_name_or_namespace():
    node = {"type": "Application", "key": "argocd/checkout", "role": "context", "props": {}}
    [target] = derive([node])
    assert target["namespace"] == "argocd" and target["name"] == "checkout"


# -- app-role Commit / PullRequest (a person reviews; never auto) ------------


def test_app_pull_request_is_revertible_with_human_review():
    node = {
        "type": "PullRequest",
        "key": "demo/shop#42",
        "role": "pull_request",
        "props": {"number": 42, "repo": "demo/shop"},
    }
    assert derive([node]) == [
        {
            "kind": "PullRequest",
            "api_version": None,
            "namespace": None,
            "name": "42",
            "repo": "demo/shop",
            "actions": ["revert_pr"],
            "human_review": True,
            "from": ["demo/shop#42"],
            "derivation": "app_pull_request",
        }
    ]


def test_app_commit_is_revertible_with_human_review():
    sha = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
    node = {
        "type": "Commit",
        "key": f"demo/shop@{sha}",
        "role": "commit",
        "props": {"sha": sha, "repo": "demo/shop"},
    }
    [target] = derive([node])
    assert target["kind"] == "Commit"
    assert target["name"] == sha
    assert target["repo"] == "demo/shop"
    assert target["actions"] == ["revert_pr"]
    assert target["human_review"] is True
    assert target["derivation"] == "app_commit"


def test_config_role_commits_and_prs_are_context_only():
    nodes = [
        {"type": "Commit", "key": "demo/config@abc", "role": "context", "props": {"sha": "abc", "repo": "demo/config"}},
        {"type": "PullRequest", "key": "demo/config#7", "role": "context", "props": {"number": 7, "repo": "demo/config"}},
    ]
    assert derive(nodes) == []


# -- everything else is evidence only ----------------------------------------


def test_other_record_types_yield_no_targets():
    types = [
        "Alert", "Event", "ImageTag", "ImageDigest", "Metric",
        "Certificate", "Volume", "PVC", "Flow", "Policy", "Freight",
    ]
    nodes = [{"type": t, "key": f"k/{i}", "role": "context", "props": {}} for i, t in enumerate(types)]
    assert derive(nodes) == []


def test_empty_input_yields_no_targets():
    assert derive([]) == []


# -- deterministic order -----------------------------------------------------


def test_targets_are_ordered_deterministically_by_kind():
    nodes = [
        {"type": "Stage", "key": "kargo/prod", "role": "context", "props": {"name": "prod", "namespace": "kargo"}},
        _rs_pod(),
        {"type": "Application", "key": "argocd/checkout", "role": "context", "props": {"name": "checkout", "namespace": "argocd"}},
        {"type": "PullRequest", "key": "demo/shop#42", "role": "pull_request", "props": {"number": 42, "repo": "demo/shop"}},
    ]
    first = derive(nodes)
    second = derive(list(reversed(nodes)))
    assert first == second
    assert [t["kind"] for t in first] == sorted(t["kind"] for t in first)


def test_the_note_states_targets_are_candidates_and_nothing_executed():
    assert "candidates" in ACTION_TARGETS_NOTE
    assert "not a proven cause" in ACTION_TARGETS_NOTE
    assert "nothing was executed" in ACTION_TARGETS_NOTE

def test_same_numbered_pull_requests_in_two_repositories_stay_separate():
    nodes = [
        {"type": "PullRequest", "key": f"{repo}#12", "role": "pull_request",
         "props": {"number": 12, "repo": repo}}
        for repo in ("acme/payments", "acme/infra-prod")
    ]
    targets = derive(nodes)
    assert [(t["repo"], t["from"]) for t in targets] == [
        ("acme/infra-prod", ["acme/infra-prod#12"]),
        ("acme/payments", ["acme/payments#12"]),
    ]
