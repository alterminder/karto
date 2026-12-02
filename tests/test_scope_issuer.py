"""The scope token issuer (``karto issue-token``): bundle verification,
manual/auto approval decisions, the TTL cap, deny_kinds, the audit record
(never the token) and ES256 keygen."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path

import jwt
import pytest
import yaml

from karto import scope_issuer
from karto.cli import main
from karto.config import build_runtime
from karto.handoff_bundle import build_bundle, verify_bundle
from karto.scope_check import ScopeChecker, load_rules

ROOT = Path(__file__).resolve().parents[1]
ISS, AUD = "karto-scope-issuer", "agentgateway"


def _config(tmp_path):
    data = yaml.safe_load((ROOT / "proxy.yaml").read_text())
    data["mappings"] = str(ROOT / "mappings")
    data["evidence_root"] = str(tmp_path / "evidence")
    data["repository"] = "demo/shop"
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def pod_application_bundle(tmp_path):
    """A real handoff bundle from a test session with a Pod + Application
    path (the same shape as the bundle action-targets test): Pod
    shop/checkout-7f9c owned by ReplicaSet checkout-7f9c (hash 7f9c),
    Application argocd/checkout, PullRequest demo/shop#42."""
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        graph = runtime.graph
        graph.upsert_node(
            "Pod", "shop/checkout-7f9c",
            {"name": "checkout-7f9c", "namespace": "shop", "owner_kind": "ReplicaSet",
             "owner_name": "checkout-7f9c", "template_hash": "7f9c"},
        )
        graph.upsert_node("Application", "argocd/checkout", {"name": "checkout", "namespace": "argocd"})
        graph.upsert_node("PullRequest", "demo/shop#42", {"number": 42, "repo": "demo/shop"})
        graph.upsert_edge("PullRequest", "demo/shop#42", "Pod", "shop/checkout-7f9c", "LINKS", "c1")
        graph.upsert_edge("Pod", "shop/checkout-7f9c", "Application", "argocd/checkout", "LINKS", "c1")
        runtime.ledger.record_answer(
            graph,
            {
                "found": True,
                "nodes": [
                    {"type": "PullRequest", "key": "demo/shop#42"},
                    {"type": "Pod", "key": "shop/checkout-7f9c"},
                    {"type": "Application", "key": "argocd/checkout"},
                ],
                "edges": [
                    {"type": "LINKS", "from": {"type": "PullRequest", "key": "demo/shop#42"},
                     "to": {"type": "Pod", "key": "shop/checkout-7f9c"}, "call_ids": ["c1"], "calls": []},
                    {"type": "LINKS", "from": {"type": "Pod", "key": "shop/checkout-7f9c"},
                     "to": {"type": "Application", "key": "argocd/checkout"}, "call_ids": ["c1"], "calls": []},
                ],
                "time_order": {"nodes": [], "pairs": []},
                "truncated": False, "summary": "linked", "hints": [],
            },
            start={"type": "PullRequest", "key": "demo/shop#42"},
            end={"type": "Application", "key": "argocd/checkout"},
            question="Why is checkout failing?",
        )
        runtime.fix_scope.freeze()
        scope = runtime.fix_scope.active()
        result = build_bundle(scope, runtime.ledger, "Revert the merge. Nothing was written.")
        result["path_file"] = scope.path_file
    finally:
        runtime.close()
    return Path(result["bundle_dir"]), result


def two_pod_bundle(tmp_path):
    """A bundle whose path is two Pods of one Deployment plus the app-role
    PullRequest that proves the repository (fix_scope requires it): the
    shape an auto restart policy can approve. Both Pods are owned by
    ReplicaSet checkout-7f9c (hash 7f9c) in namespace shop."""
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        graph = runtime.graph
        for name in ("checkout-7f9c", "checkout-abc12"):
            graph.upsert_node(
                "Pod", f"shop/{name}",
                {"name": name, "namespace": "shop", "owner_kind": "ReplicaSet",
                 "owner_name": "checkout-7f9c", "template_hash": "7f9c"},
            )
        graph.upsert_node("PullRequest", "demo/shop#42", {"number": 42, "repo": "demo/shop"})
        graph.upsert_edge("PullRequest", "demo/shop#42", "Pod", "shop/checkout-7f9c", "LINKS", "c1")
        graph.upsert_edge("Pod", "shop/checkout-7f9c", "Pod", "shop/checkout-abc12", "LINKS", "c1")
        runtime.ledger.record_answer(
            graph,
            {
                "found": True,
                "nodes": [
                    {"type": "PullRequest", "key": "demo/shop#42"},
                    {"type": "Pod", "key": "shop/checkout-7f9c"},
                    {"type": "Pod", "key": "shop/checkout-abc12"},
                ],
                "edges": [
                    {"type": "LINKS", "from": {"type": "PullRequest", "key": "demo/shop#42"},
                     "to": {"type": "Pod", "key": "shop/checkout-7f9c"}, "call_ids": ["c1"], "calls": []},
                    {"type": "LINKS", "from": {"type": "Pod", "key": "shop/checkout-7f9c"},
                     "to": {"type": "Pod", "key": "shop/checkout-abc12"}, "call_ids": ["c1"], "calls": []},
                ],
                "time_order": {"nodes": [], "pairs": []},
                "truncated": False, "summary": "linked", "hints": [],
            },
            start={"type": "PullRequest", "key": "demo/shop#42"},
            end={"type": "Pod", "key": "shop/checkout-abc12"},
            question="Why is checkout failing?",
        )
        runtime.fix_scope.freeze()
        scope = runtime.fix_scope.active()
        result = build_bundle(scope, runtime.ledger, "Restart the Deployment. Nothing was written.")
        result["path_file"] = scope.path_file
    finally:
        runtime.close()
    return Path(result["bundle_dir"]), result


def write_policy(tmp_path, mode="auto", **overrides):
    data = {
        "mode": mode,
        "ttl_seconds": 600,
        "max_resources": 20,
        "auto": {"namespaces": ["shop", "argocd"], "actions": []},
        "deny_kinds": [],
    }
    data.update(overrides)
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.fixture
def keys(tmp_path):
    key_path, jwks_path = scope_issuer.keygen(tmp_path / "keys")
    return key_path, jwks_path


def _issue(bundle, policy_path, key_path, **kwargs):
    return scope_issuer.issue(
        bundle, scope_issuer.load_policy(policy_path),
        key_pem=key_path.read_bytes(), issuer=ISS, audience=AUD,
        subject="fixer", **kwargs,
    )


def _decode(token, jwks_path):
    jwks = json.loads(jwks_path.read_text())
    kid = jwt.get_unverified_header(token)["kid"]
    entry = next(e for e in jwks["keys"] if e.get("kid") == kid)
    return jwt.decode(token, jwt.PyJWK(entry), algorithms=["ES256"], audience=AUD, issuer=ISS)


# -- approval decisions ------------------------------------------------------


@pytest.mark.parametrize("action", ["restart", "scale"])
def test_manual_approve_match_signs_only_selected_actions(tmp_path, keys, action):
    key_path, jwks_path = keys
    bundle, result = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, mode="manual")
    token, record, claims = _issue(
        bundle, policy, key_path, approve=result["scope_id"],
        approve_actions=[f"Deployment:shop/checkout:{action}"],
    )
    assert token and record["decision"] == "issued" and record["reasons"] == []
    decoded = _decode(token, jwks_path)
    assert decoded["iss"] == ISS and decoded["aud"] == AUD and decoded["sub"] == "fixer"
    assert decoded["scope_id"] == result["scope_id"] and decoded["run_id"] == result["run_id"]
    assert decoded["mode"] == "manual" and decoded["jti"] == record["jti"]
    assert decoded["exp"] - decoded["iat"] == 600
    manifest_bytes = (bundle / "manifest.json").read_bytes()
    assert decoded["bundle_digest"] == hashlib.sha256(manifest_bytes).hexdigest()
    identities = {(r["kind"], r["namespace"], r["name"]) for r in decoded["resources"]}
    assert ("Pod", "shop", "checkout-7f9c") in identities
    assert ("Application", "argocd", "checkout") in identities
    assert ("Deployment", "shop", "checkout") in identities  # the action target
    expected = {
        "kind": "Deployment", "api_version": "apps/v1", "namespace": "shop",
        "name": "checkout", "actions": [action],
    }
    if action == "restart":
        expected["pods"] = ["shop/checkout-7f9c"]
    assert decoded["actions"] == [expected]
    checker = ScopeChecker(
        jwks_path, ISS, AUD, load_rules(ROOT / "examples/scoped-gateway/scope-rules.yaml")
    )
    body = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "kubernetes_pods_delete",
                   "arguments": {"namespace": "shop", "name": "checkout-7f9c"}},
    }).encode()
    allowed, reason, _, _ = checker.decide(token, body)
    assert allowed == (action == "restart")
    if action != "restart":
        assert "no approved restart" in reason


@pytest.mark.parametrize("approve_actions", [
    None,
    [],
    ["restart"],
    ["Deployment:other/checkout:restart"],
    ["Deployment:shop/other:restart"],
    ["StatefulSet:shop/checkout:restart"],
    ["Deployment:shop/checkout:delete"],
    ["Deployment:shop/checkout:restart", "Application:argocd/checkout:restart"],
])
def test_manual_missing_or_unknown_action_approval_refuses(tmp_path, keys, approve_actions):
    key_path, _ = keys
    bundle, result = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, mode="manual")
    kwargs = {} if approve_actions is None else {"approve_actions": approve_actions}
    token, record, _ = _issue(
        bundle, policy, key_path, approve=result["scope_id"], **kwargs,
    )
    assert token is None and record["decision"] == "refused"
    assert any("--approve-action" in reason for reason in record["reasons"])


def test_manual_approve_mismatch_refuses(tmp_path, keys):
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, mode="manual")
    token, record, _ = _issue(
        bundle, policy, key_path, approve="not-the-scope-id",
        approve_actions=["Deployment:shop/checkout:restart"],
    )
    assert token is None and record["decision"] == "refused"
    assert record["reasons"] == ["manual mode: --approve must equal the bundle's scope_id"]


def test_manual_without_approve_refuses(tmp_path, keys):
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, mode="manual")
    token, record, _ = _issue(
        bundle, policy, key_path, approve_actions=["Deployment:shop/checkout:restart"],
    )
    assert token is None and record["decision"] == "refused"


def test_auto_pass_reads_only(tmp_path, keys):
    key_path, jwks_path = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path)  # auto, actions: [] = reads only
    token, record, _ = _issue(bundle, policy, key_path)
    assert token and record["decision"] == "issued" and record["reasons"] == []
    decoded = _decode(token, jwks_path)
    assert decoded["mode"] == "auto"
    # Reads only: the signed actions claim is EMPTY — no sync, restart, scale
    # or human-review revert_pr grant the policy never approved. Resources stay.
    assert decoded["actions"] == []
    assert ("Pod", "shop", "checkout-7f9c") in {
        (r["kind"], r["namespace"], r["name"]) for r in decoded["resources"]
    }


def test_auto_namespace_outside_allowlist_refuses(tmp_path, keys):
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, auto={"namespaces": ["shop"], "actions": []})
    token, record, _ = _issue(bundle, policy, key_path)
    assert token is None
    assert "namespace argocd is not in auto.namespaces" in record["reasons"]


def test_auto_too_many_resources_refuses(tmp_path, keys):
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, max_resources=2)
    token, record, _ = _issue(bundle, policy, key_path)
    assert token is None
    assert any("exceeds max_resources 2" in reason for reason in record["reasons"])


def test_auto_restart_only_allowlist_signs_filtered_grants(tmp_path, keys):
    key_path, jwks_path = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, auto={"namespaces": ["shop", "argocd"], "actions": ["restart"]})
    token, record, _ = _issue(bundle, policy, key_path)
    assert token and record["decision"] == "issued" and record["reasons"] == []
    decoded = _decode(token, jwks_path)
    by_kind = {entry["kind"]: entry for entry in decoded["actions"]}
    # Grants are the allowlist intersection: no scale, sync or revert_pr is
    # signed just because a path target happens to carry it.
    assert by_kind["Deployment"]["actions"] == ["restart"]
    assert by_kind["Deployment"]["pods"] == ["shop/checkout-7f9c"]
    assert by_kind["Application"]["actions"] == []
    assert by_kind["PullRequest"]["actions"] == []


def test_auto_human_review_actions_are_never_granted(tmp_path, keys):
    key_path, jwks_path = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(
        tmp_path,
        auto={"namespaces": ["shop", "argocd"], "actions": ["restart", "scale", "sync", "revert_pr"]},
    )
    token, record, _ = _issue(bundle, policy, key_path)
    assert token and record["decision"] == "issued" and record["reasons"] == []
    decoded = _decode(token, jwks_path)
    by_kind = {entry["kind"]: entry for entry in decoded["actions"]}
    assert by_kind["PullRequest"]["actions"] == []  # human review, never auto
    assert by_kind["Deployment"]["actions"] == ["restart", "scale"]
    assert by_kind["Application"]["actions"] == ["sync"]


def test_secret_is_always_denied_in_both_modes(tmp_path, keys):
    key_path, _ = keys
    bundle, result = pod_application_bundle(tmp_path)
    for mode in ("auto", "manual"):
        policy = scope_issuer.load_policy(write_policy(tmp_path, mode=mode))
        assert "Secret" in policy["deny_kinds"]
        resources = [{"kind": "Secret", "api_version": "v1", "namespace": "shop", "name": "creds"}]
        manifest = {"scope_id": result["scope_id"], "action_targets": []}
        reasons = scope_issuer.decide(policy, manifest, resources, result["scope_id"])
        assert "kind Secret is denied (deny_kinds)" in reasons
    # A listed kind is denied too, even in manual mode with a matching approve.
    policy = write_policy(tmp_path, mode="manual", deny_kinds=["Pod"])
    token, record, _ = _issue(
        bundle, policy, key_path, approve=result["scope_id"],
        approve_actions=["Deployment:shop/checkout:restart"],
    )
    assert token is None
    assert "kind Pod is denied (deny_kinds)" in record["reasons"]


def test_ttl_is_capped_at_900(tmp_path, keys):
    key_path, jwks_path = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, ttl_seconds=86400)
    assert scope_issuer.load_policy(policy)["ttl_seconds"] == 900
    token, _, _ = _issue(bundle, policy, key_path)
    decoded = _decode(token, jwks_path)
    assert decoded["exp"] - decoded["iat"] == 900


def test_malformed_policy_refuses(tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("mode: sometimes\n")
    with pytest.raises(ValueError):
        scope_issuer.load_policy(path)
    path.write_text(yaml.safe_dump({"mode": "auto"}))  # no max_resources / auto
    with pytest.raises(ValueError):
        scope_issuer.load_policy(path)


# -- the restart pods claim --------------------------------------------------


def _deployment_manifest(from_keys, kind="Deployment", actions=("restart", "scale")):
    return {
        "scope_id": "scope-1",
        "action_targets": [{
            "kind": kind, "api_version": "apps/v1", "namespace": "shop",
            "name": "checkout", "actions": list(actions),
            "from": list(from_keys), "derivation": "pod_owner_replicaset",
        }],
    }


def _pod_node(key, namespace, name):
    return {"type": "Pod", "key": key, "props": {"namespace": namespace, "name": name}}


def _manual_policy(tmp_path):
    return scope_issuer.load_policy(write_policy(tmp_path, mode="manual"))


def test_restart_pods_only_from_same_namespace_path_pods(tmp_path):
    nodes = [
        _pod_node("shop/checkout-7f9c", "shop", "checkout-7f9c"),
        _pod_node("shop/checkout-abc12", "shop", "checkout-abc12"),
        _pod_node("other/checkout-7f9c", "other", "checkout-7f9c"),
        {"type": "Event", "key": "shop/not-a-pod", "props": {"namespace": "shop", "name": "not-a-pod"}},
    ]
    manifest = _deployment_manifest(
        ["shop/checkout-7f9c", "shop/checkout-abc12", "other/checkout-7f9c", "shop/not-a-pod"]
    )
    _, actions = scope_issuer.scope_lists(
        manifest, nodes, _manual_policy(tmp_path),
        approve_actions=["Deployment:shop/checkout:restart", "Deployment:shop/checkout:scale"],
    )
    assert actions == [{
        "kind": "Deployment", "api_version": "apps/v1", "namespace": "shop",
        "name": "checkout", "actions": ["restart", "scale"],
        "pods": ["shop/checkout-7f9c", "shop/checkout-abc12"],
    }]


def test_restart_dropped_without_same_namespace_pods(tmp_path):
    policy = _manual_policy(tmp_path)
    approvals = ["Deployment:shop/checkout:restart", "Deployment:shop/checkout:scale"]
    # A from-key whose Pod lives in another namespace: no pods, restart gone.
    manifest = _deployment_manifest(["other/checkout-7f9c"])
    nodes = [_pod_node("other/checkout-7f9c", "other", "checkout-7f9c")]
    _, actions = scope_issuer.scope_lists(manifest, nodes, policy, approvals)
    assert actions[0]["actions"] == ["scale"] and "pods" not in actions[0]
    # A from-key with no Pod node at all, and an empty from list.
    for from_keys, nodes in ((["shop/gone"], []), ([], [])):
        _, actions = scope_issuer.scope_lists(_deployment_manifest(from_keys), nodes, policy, approvals)
        assert actions[0]["actions"] == ["scale"] and "pods" not in actions[0]
    # A Pod node without a name in its props is not a deletable pod.
    nodes = [{"type": "Pod", "key": "shop/checkout-7f9c", "props": {"namespace": "shop"}}]
    _, actions = scope_issuer.scope_lists(_deployment_manifest(["shop/checkout-7f9c"]), nodes, policy, approvals)
    assert actions[0]["actions"] == ["scale"] and "pods" not in actions[0]


def test_no_pods_without_approved_restart(tmp_path):
    nodes = [_pod_node("shop/checkout-7f9c", "shop", "checkout-7f9c")]
    manifest = _deployment_manifest(["shop/checkout-7f9c"])
    # auto with an empty allowlist: reads only, no actions and no pods.
    policy = scope_issuer.load_policy(write_policy(tmp_path))
    _, actions = scope_issuer.scope_lists(manifest, nodes, policy)
    assert actions == []
    # A target whose actions do not include restart gets no pods claim.
    manifest = _deployment_manifest(["shop/checkout-7f9c"], actions=("scale",))
    _, actions = scope_issuer.scope_lists(
        manifest, nodes, _manual_policy(tmp_path),
        approve_actions=["Deployment:shop/checkout:restart", "Deployment:shop/checkout:scale"],
    )
    assert actions[0]["actions"] == ["scale"] and "pods" not in actions[0]
    # Only Deployment entries carry pods, whatever the action list says.
    manifest = _deployment_manifest(["shop/checkout-7f9c"], kind="StatefulSet", actions=("restart",))
    _, actions = scope_issuer.scope_lists(
        manifest, nodes, _manual_policy(tmp_path),
        approve_actions=["StatefulSet:shop/checkout:restart"],
    )
    assert actions[0]["actions"] == ["restart"] and "pods" not in actions[0]


def test_auto_restart_allowlist_signs_pods(tmp_path, keys):
    key_path, jwks_path = keys
    bundle, _ = two_pod_bundle(tmp_path)
    policy = write_policy(tmp_path, auto={"namespaces": ["shop"], "actions": ["restart"]})
    token, record, _ = _issue(bundle, policy, key_path)
    assert token and record["decision"] == "issued" and record["reasons"] == []
    decoded = _decode(token, jwks_path)
    assert decoded["actions"][0] == {
        "kind": "Deployment", "api_version": "apps/v1", "namespace": "shop",
        "name": "checkout", "actions": ["restart"],
        "pods": ["shop/checkout-7f9c", "shop/checkout-abc12"],
    }
    # The app-role PullRequest every frozen path carries proves the repo but
    # is human_review: it contributes no actions in auto mode.
    pr = decoded["actions"][1]
    assert pr["kind"] == "PullRequest" and pr["actions"] == [] and "pods" not in pr


def test_auto_listed_revert_pr_is_still_not_granted(tmp_path, keys):
    key_path, jwks_path = keys
    bundle, _ = two_pod_bundle(tmp_path)
    policy = write_policy(
        tmp_path, auto={"namespaces": ["shop"], "actions": ["restart", "revert_pr"]}
    )
    token, record, _ = _issue(bundle, policy, key_path)
    assert token and record["decision"] == "issued" and record["reasons"] == []
    decoded = _decode(token, jwks_path)
    assert decoded["actions"][0]["actions"] == ["restart"]
    assert decoded["actions"][1]["kind"] == "PullRequest"
    assert decoded["actions"][1]["actions"] == []


# -- the GitHub action schema -----------------------------------------------


def _github_manifest(repo="demo/shop", kind="PullRequest", name="42", from_keys=None, approved_paths=None):
    target = {
        "kind": kind, "api_version": None, "namespace": None, "name": name,
        "repo": repo, "actions": ["revert_pr"], "human_review": True,
        "from": list(from_keys if from_keys is not None else [f"demo/shop#{name}"]),
        "derivation": "app_pull_request",
    }
    manifest = {"scope_id": "scope-1", "generation": 1, "action_targets": [target]}
    if approved_paths is not None:
        manifest["approved_paths"] = approved_paths
    return manifest


def _pr_node(key, number, repo="demo/shop", base_ref=None):
    props = {"number": number, "repo": repo}
    if base_ref is not None:
        props["base_ref"] = base_ref
    return {"type": "PullRequest", "key": key, "props": props}


def test_github_revert_pr_signs_repo_from_provenance(tmp_path):
    manifest = _github_manifest()
    nodes = [_pr_node("demo/shop#42", 42)]
    _, actions = scope_issuer.scope_lists(
        manifest, nodes, _manual_policy(tmp_path), approve_actions=["PullRequest:42:revert_pr"],
    )
    assert actions == [{
        "kind": "PullRequest", "api_version": None, "namespace": None,
        "name": "42", "actions": ["revert_pr"], "repo": "demo/shop",
    }]


def test_github_revert_pr_dropped_without_repo(tmp_path):
    policy = _manual_policy(tmp_path)
    approvals = ["PullRequest:42:revert_pr"]
    for repo in (None, "", 42):
        _, actions = scope_issuer.scope_lists(
            _github_manifest(repo=repo), [_pr_node("demo/shop#42", 42)], policy, approvals,
        )
        # Manual mode signs no entry whose only approved action was dropped.
        assert actions == []


def test_github_base_branch_and_approved_paths(tmp_path):
    manifest = _github_manifest(approved_paths=["src/app.py", "README.md"])
    nodes = [_pr_node("demo/shop#42", 42, base_ref="main")]
    _, actions = scope_issuer.scope_lists(
        manifest, nodes, _manual_policy(tmp_path), approve_actions=["PullRequest:42:revert_pr"],
    )
    assert actions[0]["base_branch"] == "main"
    assert actions[0]["approved_paths"] == ["src/app.py", "README.md"]
    # No base_ref in the path: the field is omitted (the checker fails closed).
    _, actions = scope_issuer.scope_lists(
        _github_manifest(), [_pr_node("demo/shop#42", 42)], _manual_policy(tmp_path),
        approve_actions=["PullRequest:42:revert_pr"],
    )
    assert "base_branch" not in actions[0] and "approved_paths" not in actions[0]


def test_github_commit_base_branch_from_linked_pr(tmp_path):
    manifest = _github_manifest(
        kind="Commit", name="abc123", from_keys=["demo/shop@abc123"],
    )
    nodes = [
        {"type": "Commit", "key": "demo/shop@abc123",
         "props": {"sha": "abc123", "repo": "demo/shop", "pr_number": 42}},
        _pr_node("demo/shop#42", 42, base_ref="main"),
    ]
    _, actions = scope_issuer.scope_lists(
        manifest, nodes, _manual_policy(tmp_path), approve_actions=["Commit:abc123:revert_pr"],
    )
    assert actions[0]["repo"] == "demo/shop" and actions[0]["base_branch"] == "main"


def test_issue_signs_generation_and_github_repo(tmp_path, keys):
    key_path, jwks_path = keys
    bundle, result = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, mode="manual")
    token, record, _ = _issue(
        bundle, policy, key_path, approve=result["scope_id"],
        approve_actions=["PullRequest:42:revert_pr"],
    )
    assert token and record["decision"] == "issued"
    decoded = _decode(token, jwks_path)
    assert decoded["generation"] == result["generation"]
    pr = next(e for e in decoded["actions"] if e["kind"] == "PullRequest")
    assert pr["actions"] == ["revert_pr"] and pr["repo"] == "demo/shop"


# -- bundle verification -----------------------------------------------------


def test_tampered_bundle_refuses_and_signs_nothing(tmp_path, keys):
    key_path, _ = keys
    bundle, result = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path)
    path_file = bundle / result["path_file"]
    path_file.write_bytes(path_file.read_bytes() + b"x")
    with pytest.raises(ValueError, match="manifest digest"):
        _issue(bundle, policy, key_path)
    assert not (bundle.parent / "issued").exists()


def test_symlinked_bundle_file_refuses(tmp_path, keys):
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (bundle / "mcp.json").unlink()
    (bundle / "mcp.json").symlink_to(outside)
    with pytest.raises(ValueError):
        _issue(bundle, policy, key_path)


def test_symlinked_bundle_directory_refuses(tmp_path):
    bundle, _ = pod_application_bundle(tmp_path)
    link = tmp_path / "bundle-link"
    link.symlink_to(bundle)
    with pytest.raises(ValueError):
        verify_bundle(link)  # unresolved: the anchored walk refuses the symlink


def test_symlinked_bundle_directory_refused_by_issue(tmp_path, keys):
    """The production path: issue() must keep the supplied components (no
    resolve() before the verifier), so a symlink to a genuine bundle is
    refused and nothing is signed or written."""
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    link = tmp_path / "bundle-link"
    link.symlink_to(bundle)
    with pytest.raises(ValueError):
        _issue(link, write_policy(tmp_path), key_path)
    assert not (tmp_path / "issued").exists()
    assert not (bundle.parent / "issued").exists()


def test_dotdot_through_a_symlink_refused_by_issue(tmp_path, keys):
    """'link/../<bundle>' must not be collapsed lexically into the genuine
    bundle: the supplied '..' is refused before any normalization, so
    nothing is signed and no audit file is written."""
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    link = bundle.parent / "link"
    link.symlink_to(tmp_path)  # a directory symlink elsewhere
    tricky = bundle.parent / "link" / ".." / bundle.name
    assert Path(os.path.abspath(tricky)) == bundle  # what abspath would sign
    with pytest.raises(ValueError, match="must not contain '..' components"):
        _issue(tricky, write_policy(tmp_path), key_path)
    assert not (bundle.parent / "issued").exists()
    assert not (tmp_path / "issued").exists()


# -- the audit record --------------------------------------------------------


def test_audit_record_has_no_token(tmp_path, keys):
    key_path, _ = keys
    bundle, result = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path)
    token, record, claims = _issue(bundle, policy, key_path)
    audit_dir = bundle.parent / "issued"  # next to the bundle, never inside
    assert audit_dir.is_dir() and not audit_dir.is_relative_to(bundle)
    files = list(audit_dir.iterdir())
    assert len(files) == 1 and files[0].name == record["jti"] + ".json"
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    text = files[0].read_text()
    assert token not in text
    saved = json.loads(text)
    assert saved == record
    assert saved["scope_id"] == result["scope_id"]
    assert saved["decision"] == "issued" and saved["reasons"] == []
    canonical = json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
    assert saved["claims_sha256"] == hashlib.sha256(canonical).hexdigest()
    assert saved["iat"] == claims["iat"] and saved["exp"] == claims["exp"]


def test_refusal_also_writes_an_audit_record(tmp_path, keys):
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, mode="manual")
    token, record, _ = _issue(bundle, policy, key_path, approve="wrong")
    assert token is None
    saved = json.loads((bundle.parent / "issued" / f"{record['jti']}.json").read_text())
    assert saved["decision"] == "refused" and saved["reasons"]


def test_audit_dir_inside_the_bundle_refuses(tmp_path, keys):
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path)
    with pytest.raises(ValueError, match="never be inside"):
        _issue(bundle, policy, key_path, audit_dir=bundle / "issued")
    assert not (bundle / "issued").exists()


# -- keygen ------------------------------------------------------------------


def test_keygen_creates_private_key_and_jwks(tmp_path, keys):
    key_path, jwks_path = keys
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    jwks = json.loads(jwks_path.read_text())
    entry = jwks["keys"][0]
    assert (entry["kty"], entry["crv"], entry["alg"]) == ("EC", "P-256", "ES256")
    bundle, _ = pod_application_bundle(tmp_path)
    token, _, _ = _issue(bundle, write_policy(tmp_path), key_path)
    header = jwt.get_unverified_header(token)
    assert header["kid"] == jwks["keys"][0]["kid"]  # RFC 7638 thumbprint, no shared state
    with pytest.raises(FileExistsError):
        scope_issuer.keygen(tmp_path / "keys")  # never overwrites


# -- the CLI -----------------------------------------------------------------


def test_cli_prints_the_token_on_stdout_only(tmp_path, keys, capsys):
    key_path, jwks_path = keys
    bundle, result = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, mode="manual")
    code = main([
        "issue-token", "--bundle", str(bundle), "--policy", str(policy),
        "--key", str(key_path), "--issuer", ISS, "--audience", AUD,
        "--subject", "fixer", "--approve", result["scope_id"],
        "--approve-action", "Deployment:shop/checkout:restart",
        "--approve-action", "PullRequest:42:revert_pr",
    ])
    out, err = capsys.readouterr()
    assert code == 0
    token = out.strip()
    assert token and "\n" not in token
    decoded = _decode(token, jwks_path)
    assert decoded["scope_id"] == result["scope_id"]
    assert {
        (entry["kind"], entry["namespace"], entry["name"]): entry["actions"]
        for entry in decoded["actions"]
    } == {
        ("Deployment", "shop", "checkout"): ["restart"],
        ("PullRequest", None, "42"): ["revert_pr"],
    }
    assert result["scope_id"] in err and token not in err  # the summary, for the approver


def test_cli_refusal_exits_nonzero_with_reasons(tmp_path, keys, capsys):
    key_path, _ = keys
    bundle, _ = pod_application_bundle(tmp_path)
    policy = write_policy(tmp_path, auto={"namespaces": ["elsewhere"], "actions": []})
    code = main([
        "issue-token", "--bundle", str(bundle), "--policy", str(policy),
        "--key", str(key_path), "--issuer", ISS, "--audience", AUD, "--subject", "fixer",
    ])
    out, err = capsys.readouterr()
    assert code == 1 and out == ""
    assert "namespace shop is not in auto.namespaces" in err
    assert "namespace argocd is not in auto.namespaces" in err


def test_cli_keygen(tmp_path, capsys):
    code = main(["issue-token", "--keygen", str(tmp_path / "keys")])
    out, _ = capsys.readouterr()
    assert code == 0 and out == ""
    assert (tmp_path / "keys" / "key.pem").is_file()
    assert (tmp_path / "keys" / "jwks.json").is_file()

def test_the_approval_summary_shows_what_a_github_grant_allows():
    """The approver must see the repository, base branch and files a
    revert_pr grant writes to, not only the PR number."""
    claims = {
        "scope_id": "s1", "run_id": "r1", "mode": "manual", "iat": 0, "exp": 900,
        "bundle_digest": "d", "resources": [],
        "actions": [{
            "kind": "PullRequest", "namespace": None, "name": "12", "actions": ["revert_pr"],
            "repo": "acme/payments", "base_branch": "release",
            "approved_paths": ["src/app.py", "src/lib/a.py"],
        }],
    }
    text = scope_issuer.summary(claims)
    assert "acme/payments" in text and "release" in text
    assert "src/app.py" in text and "src/lib/a.py" in text
