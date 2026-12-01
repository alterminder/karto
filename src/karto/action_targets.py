"""Action targets derived from a frozen fix-scope path.

A target is a resource an agent could later act on, derived deterministically
from the path's records. This is *input* a later token issuer signs from; it
executes nothing and writes nothing. The proxy stays read-only.

``derive(nodes)`` is pure: it takes the frozen scope's node views (each a dict
with ``type``, ``key``, ``props`` and the scope-assigned ``role``) and returns a
deduplicated, deterministically ordered list of targets. Every target carries
``kind``, ``api_version``, ``namespace``, ``name``, ``actions`` (action
classes), ``from`` (the path node key(s) it was derived from) and ``derivation``
(a fixed string naming the rule).

Rules:
* Pod owned by a ReplicaSet whose name ends with ``-<template_hash>`` -> the
  ``apps/v1`` Deployment named by stripping that suffix, same namespace,
  actions ``["restart", "scale"]``. Any other owner shape (StatefulSet,
  DaemonSet, Job, a hash mismatch, a missing hash) -> a target naming that
  owner kind/name with ``actions: []`` and a not-supported derivation; a
  Deployment is never guessed. A Pod with no owner yields no target.
* Application (argoproj.io/v1alpha1) -> itself, actions ``["sync"]``.
* Stage (kargo.akuity.io/v1alpha1) -> itself, actions ``["promote"]``, plus the
  current Freight name when the record carries it (so a later issuer can
  enforce "only to Freight that previously ran healthy").
* App-role Commit/PullRequest -> actions ``["revert_pr"]`` with a human-review
  flag (never auto). Config-role commits/PRs are context-only: no target.
* Every other record type (Alert, Event, ImageTag, ImageDigest, Metric,
  Certificate, Volume, PVC, Flow, Policy, ...) -> no target; evidence only.

The owner is read from ``metadata.ownerReferences[0]`` (the mapping language
cannot filter ``controller: true``): the first reference is used as a fallback
and may not be the controller. The hash-suffix check is what keeps a Deployment
from being guessed — only a ReplicaSet owner whose name ends with
``-<template_hash>`` derives one.
"""

from __future__ import annotations

from typing import Any

ACTION_TARGETS_NOTE = (
    "action targets are candidates derived from linked records, not a proven "
    "cause, and nothing was executed."
)


def derive(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the deduplicated, deterministically ordered action targets."""
    targets: dict[tuple[Any, ...], dict[str, Any]] = {}
    for node in nodes:
        for target in _targets_for_node(node):
            identity = (
                target["kind"],
                target["api_version"],
                target["namespace"],
                target["name"],
                target.get("repo"),  # PR #12 in two repositories is two targets
            )
            existing = targets.get(identity)
            if existing is None:
                targets[identity] = target
            else:
                existing["from"] = sorted(set(existing["from"]) | set(target["from"]))
    order = sorted(
        targets,
        key=lambda i: (i[0], i[1] or "", i[2] or "", i[3], i[4] or ""),
    )
    return [targets[identity] for identity in order]


def _targets_for_node(node: dict[str, Any]) -> list[dict[str, Any]]:
    node_type = node.get("type")
    if node_type == "Pod":
        return _pod_targets(node)
    if node_type == "Application":
        return [_application_target(node)]
    if node_type == "Stage":
        return [_stage_target(node)]
    if node_type in ("Commit", "PullRequest"):
        # Config-role records are context-only; app-role records are revertible.
        if node.get("role") == "context":
            return []
        return [_github_target(node)]
    return []


def _identity(node: dict[str, Any]) -> tuple[Any, Any]:
    props = node.get("props") or {}
    key = node.get("key", "")
    namespace = props.get("namespace")
    name = props.get("name")
    if (namespace is None or name is None) and "/" in key:
        key_ns, _, key_name = key.partition("/")
        namespace = key_ns if namespace is None else namespace
        name = key_name if name is None else name
    return namespace, name


def _pod_targets(node: dict[str, Any]) -> list[dict[str, Any]]:
    props = node.get("props") or {}
    key = node.get("key", "")
    namespace, _ = _identity(node)
    owner_kind = props.get("owner_kind")
    owner_name = props.get("owner_name")
    template_hash = props.get("template_hash")
    if not (
        isinstance(owner_kind, str)
        and owner_kind
        and isinstance(owner_name, str)
        and owner_name
    ):
        return []
    if (
        owner_kind == "ReplicaSet"
        and isinstance(template_hash, str)
        and template_hash
        and owner_name.endswith("-" + template_hash)
    ):
        deployment_name = owner_name[: -(len(template_hash) + 1)]
        if deployment_name:
            return [
                {
                    "kind": "Deployment",
                    "api_version": "apps/v1",
                    "namespace": namespace,
                    "name": deployment_name,
                    "actions": ["restart", "scale"],
                    "from": [key],
                    "derivation": "pod_owner_replicaset",
                }
            ]
    return [
        {
            "kind": owner_kind,
            "api_version": None,
            "namespace": namespace,
            "name": owner_name,
            "actions": [],
            "from": [key],
            "derivation": "owner_not_supported",
        }
    ]


def _application_target(node: dict[str, Any]) -> dict[str, Any]:
    namespace, name = _identity(node)
    return {
        "kind": "Application",
        "api_version": "argoproj.io/v1alpha1",
        "namespace": namespace,
        "name": name,
        "actions": ["sync"],
        "from": [node.get("key", "")],
        "derivation": "application_sync",
    }


def _stage_target(node: dict[str, Any]) -> dict[str, Any]:
    namespace, name = _identity(node)
    target = {
        "kind": "Stage",
        "api_version": "kargo.akuity.io/v1alpha1",
        "namespace": namespace,
        "name": name,
        "actions": ["promote"],
        "from": [node.get("key", "")],
        "derivation": "stage_promote",
    }
    freight = (node.get("props") or {}).get("freight")
    if isinstance(freight, str) and freight:
        target["freight"] = freight
    return target


def _github_target(node: dict[str, Any]) -> dict[str, Any]:
    node_type = node["type"]
    props = node.get("props") or {}
    key = node.get("key", "")
    if node_type == "PullRequest":
        name = props.get("number")
        if name is None:
            name = key.rsplit("#", 1)[-1]
        derivation = "app_pull_request"
    else:
        name = props.get("sha")
        if name is None:
            name = key.rsplit("@", 1)[-1]
        derivation = "app_commit"
    return {
        "kind": node_type,
        "api_version": None,
        "namespace": None,
        "name": str(name),
        "repo": props.get("repo"),
        "actions": ["revert_pr"],
        "human_review": True,
        "from": [key],
        "derivation": derivation,
    }