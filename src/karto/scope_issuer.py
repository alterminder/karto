"""The scope token issuer (graph-scoped gateway access, steps 2-3).

``karto issue-token`` reads a handoff bundle, verifies every manifest digest
through the bundle module's anchored ``O_NOFOLLOW`` reads, applies an approval
policy (``manual``: a person confirms ``--approve <scope_id>`` and selects
``--approve-action`` grants; ``auto``: the policy's allowlists and limits
must all pass) and signs a short-lived ES256 JWT listing the approved scope.
It is read-only with respect to every
upstream system: the only writes are the audit record in the audit directory
and, for ``--keygen``, the key pair it is asked to create.

Token claims (also documented in docs/design/graph-scoped-gateway-access.md):
``iss``, ``aud``, ``sub``, ``iat``, ``exp``, ``jti``, ``scope_id``, ``run_id``,
``generation`` (the manifest's frozen generation), ``bundle_digest`` (SHA-256
of manifest.json), ``mode``, ``resources`` (the
path's Kubernetes records plus the action targets, each ``{kind, api_version,
namespace, name}``) and ``actions`` (approved actions only: manual mode
intersects target actions with explicit target/action selections; auto mode
keeps only allowlisted actions, and an empty allowlist signs an empty list —
reads only). With ``agent_id`` (``--agent-id``) the token also carries
``cnf: {"x5t#S256": <thumbprint>}``: the RFC 8705 §3.1 certificate-bound
confirmation claim, the base64url SHA-256 of the DER of the agent's client
certificate (given as ``--agent-cert`` PEM). agentgateway forwards the
verified downstream SPIFFE ID from ``source.tls`` and the checker re-derives
the thumbprint from the forwarded client-certificate PEM, so a stolen token
is useless without the agent's mTLS private key. Without ``agent_id`` no
``cnf`` is signed and the token stays a bearer token, exactly as before.
A Deployment entry with an approved ``restart`` carries ``pods``:
namespace/name keys of the same-namespace path Pods it was derived from;
without such pods the restart action is dropped. The only write this can
grant is deleting one of those pods so its ReplicaSet recreates it (step 3).

The audit record never contains the token: jti, scope_id, run_id,
bundle_digest, mode, decision, reasons, the SHA-256 of the canonical claims
JSON, iat and exp.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import jwt
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm

from .cert_binding import (
    cert_spiffe_id,
    cert_thumbprint_s256,
    parse_agent_cert,
    valid_spiffe_id,
)
from .handoff_bundle import verify_bundle

TTL_CAP = 900  # hard cap: a token lives at most 15 minutes
ALWAYS_DENIED = frozenset({"Secret"})


# Node type -> (kind, apiVersion) for the path's Kubernetes records. A node
# without a namespace and name in its props is not a named resource and is
# skipped (for example the events_list Event summary identity).
K8S_KINDS = {
    "Pod": ("Pod", "v1"),
    "Event": ("Event", "v1"),
    "Application": ("Application", "argoproj.io/v1alpha1"),
    "Stage": ("Stage", "kargo.akuity.io/v1alpha1"),
    "Freight": ("Freight", "kargo.akuity.io/v1alpha1"),
    "Certificate": ("Certificate", "cert-manager.io/v1"),
    "Volume": ("Volume", "longhorn.io/v1beta2"),
    "PVC": ("PersistentVolumeClaim", "v1"),
}
POLICY_API_VERSIONS = {
    "CiliumNetworkPolicy": "cilium.io/v2",
    "NetworkPolicy": "networking.k8s.io/v1",
}


# -- policy ------------------------------------------------------------------


def _str_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"policy {label} must be a list of strings")
    return list(value)


def load_policy(path: str | Path) -> dict[str, Any]:
    """The validated approval policy; ValueError on anything malformed.
    ``ttl_seconds`` is capped at 900; ``deny_kinds`` always includes Secret."""
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise ValueError("policy must be a YAML mapping")
    mode = data.get("mode")
    if mode not in ("manual", "auto"):
        raise ValueError("policy mode must be manual or auto")
    ttl = data.get("ttl_seconds", TTL_CAP)
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0:
        raise ValueError("policy ttl_seconds must be a positive integer")
    policy: dict[str, Any] = {
        "mode": mode,
        "ttl_seconds": min(ttl, TTL_CAP),
        "deny_kinds": sorted(set(_str_list(data.get("deny_kinds", []), "deny_kinds")) | ALWAYS_DENIED),
    }
    if mode == "auto":
        maximum = data.get("max_resources")
        if not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 1:
            raise ValueError("auto policy needs a positive integer max_resources")
        auto = data.get("auto")
        if not isinstance(auto, dict):
            raise ValueError("auto policy needs an auto section")
        policy["max_resources"] = maximum
        policy["auto"] = {
            "namespaces": _str_list(auto.get("namespaces"), "auto.namespaces"),
            # An empty action allowlist means reads only.
            "actions": _str_list(auto.get("actions"), "auto.actions"),
        }
    return policy


# -- the approved scope, from verified bundle data only ----------------------


def path_resources(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The path's Kubernetes records as {kind, api_version, namespace, name}."""
    out = []
    for node in nodes:
        props = node.get("props") or {}
        namespace, name = props.get("namespace"), props.get("name")
        if not (isinstance(namespace, str) and namespace and isinstance(name, str) and name):
            continue
        node_type = node.get("type")
        if node_type == "Policy":
            kind = props.get("kind")
            api_version = POLICY_API_VERSIONS.get(kind)
            if api_version is None:
                continue
        elif node_type in K8S_KINDS:
            kind, api_version = K8S_KINDS[node_type]
        else:
            continue
        out.append({"kind": kind, "api_version": api_version, "namespace": namespace, "name": name})
    return out


def _action_selector(target: dict[str, Any], action: str) -> str:
    name = f"{target['namespace']}/{target['name']}" if target.get("namespace") else target["name"]
    return f"{target['kind']}:{name}:{action}"


def _github_base_branch(
    target: dict[str, Any], node_by_key: dict[Any, dict[str, Any]], nodes: list[dict[str, Any]]
) -> str | None:
    """The trusted base/default branch for a GitHub target, from the verified
    path's PullRequest ``base_ref`` only (never tool arguments). A PullRequest
    target reads its own node; a Commit target reads the PR it joins to
    (repo + pr_number). None when the path carries no such branch."""
    if target["kind"] == "PullRequest":
        for key in target.get("from") or []:
            node = node_by_key.get(key)
            if node and node.get("type") == "PullRequest":
                base = (node.get("props") or {}).get("base_ref")
                if isinstance(base, str) and base:
                    return base
        return None
    for key in target.get("from") or []:
        node = node_by_key.get(key)
        if not node or node.get("type") != "Commit":
            continue
        props = node.get("props") or {}
        number = props.get("pr_number")
        repo = props.get("repo") or target.get("repo")
        if number is None:
            continue
        for pr in nodes:
            if pr.get("type") != "PullRequest":
                continue
            pprops = pr.get("props") or {}
            if str(pprops.get("number")) == str(number) and (pprops.get("repo") or repo) == repo:
                base = pprops.get("base_ref")
                if isinstance(base, str) and base:
                    return base
    return None


def scope_lists(
    manifest: dict[str, Any], nodes: list[dict[str, Any]], policy: dict[str, Any],
    approve_actions: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(resources, actions) claims: the path's Kubernetes records plus the
    manifest's action targets (never brief prose), deduplicated and ordered.
    ``actions`` lists APPROVED actions only: manual mode intersects target
    actions with explicit selections; auto mode keeps only allowlisted actions
    (an empty allowlist approves reads only, so the claim is an empty list), and a
    human-review target never contributes actions in auto mode. A Deployment
    entry with an approved ``restart`` also carries ``pods``: the
    namespace/name keys of the same-namespace path Pods it was derived from
    (the target's ``from``). Without such pods the restart action is dropped:
    a restart deletes a path Pod so its ReplicaSet recreates it. A
    Commit/PullRequest entry carries its nonempty ``repo`` from verified
    target provenance; an approved ``revert_pr`` without one is dropped. An
    approved ``revert_pr`` also carries the trusted ``base_branch`` (the path
    PullRequest's ``base_ref``) and the manifest's ``approved_paths`` when
    present, for the GitHub checker."""
    targets = manifest["action_targets"]
    resources = path_resources(nodes)
    actions = []
    pod_props = {
        node.get("key"): node.get("props") or {}
        for node in nodes
        if node.get("type") == "Pod"
    }
    auto_allowed = set(policy["auto"]["actions"]) if policy["mode"] == "auto" else None
    manual_allowed = set(approve_actions or [])
    node_by_key = {node.get("key"): node for node in nodes}
    for target in targets:
        if (
            not isinstance(target, dict)
            or not isinstance(target.get("kind"), str)
            or not isinstance(target.get("name"), str)
        ):
            raise ValueError("manifest action target is malformed")
        resources.append(
            {
                "kind": target["kind"],
                "api_version": target.get("api_version"),
                "namespace": target.get("namespace"),
                "name": target["name"],
            }
        )
        if auto_allowed is not None:
            approved = (
                [] if target.get("human_review")
                else [a for a in target.get("actions") or [] if a in auto_allowed]
            )
        else:
            approved = [
                action for action in target.get("actions") or []
                if _action_selector(target, action) in manual_allowed
            ]
        entry = {
            "kind": target["kind"],
            "api_version": target.get("api_version"),
            "namespace": target.get("namespace"),
            "name": target["name"],
            "actions": approved,
        }
        if target["kind"] in ("Commit", "PullRequest"):
            # The repository comes only from the verified target provenance,
            # never tool arguments or OAuth resource parameters. An approved
            # revert_pr without a nonempty repo is dropped (fail closed), like
            # a restart without path pods.
            repo = target.get("repo")
            if isinstance(repo, str) and repo:
                entry["repo"] = repo
                if "revert_pr" in approved:
                    base = _github_base_branch(target, node_by_key, nodes)
                    if base:
                        entry["base_branch"] = base
                    paths = manifest.get("approved_paths")
                    if isinstance(paths, list) and paths and all(isinstance(p, str) and p for p in paths):
                        entry["approved_paths"] = list(paths)
            elif "revert_pr" in approved:
                entry["actions"] = [a for a in approved if a != "revert_pr"]
        if target["kind"] == "Deployment" and "restart" in approved:
            pods = set()
            for key in target.get("from") or []:
                props = pod_props.get(key)
                if not isinstance(props, dict):
                    continue
                namespace, name = props.get("namespace"), props.get("name")
                if (
                    isinstance(namespace, str) and namespace
                    and namespace == target.get("namespace")
                    and isinstance(name, str) and name
                ):
                    pods.add(f"{namespace}/{name}")
            if pods:
                entry["pods"] = sorted(pods)
            else:
                entry["actions"] = [a for a in approved if a != "restart"]
        if auto_allowed is not None or entry["actions"]:
            actions.append(entry)
    if auto_allowed is not None and not auto_allowed:
        actions = []  # reads only: no action class is approved
    unique: dict[tuple, dict[str, Any]] = {}
    for resource in resources:
        identity = (
            resource["kind"],
            resource["api_version"] or "",
            resource["namespace"] or "",
            resource["name"],
        )
        unique[identity] = resource
    return [unique[identity] for identity in sorted(unique)], actions


def decide(
    policy: dict[str, Any],
    manifest: dict[str, Any],
    resources: list[dict[str, Any]],
    approve: str | None,
) -> list[str]:
    """The failed conditions; an empty list means the token may be signed.
    deny_kinds applies in both modes: Secret is never in an issued scope."""
    reasons: list[str] = []
    denied = set(policy["deny_kinds"])
    for resource in resources:
        if resource["kind"] in denied:
            reasons.append(f"kind {resource['kind']} is denied (deny_kinds)")
    if policy["mode"] == "manual":
        if approve != manifest["scope_id"]:
            reasons.append("manual mode: --approve must equal the bundle's scope_id")
    else:
        auto = policy["auto"]
        namespaces = set(auto["namespaces"])
        for namespace in sorted({r["namespace"] for r in resources if r["namespace"]}):
            if namespace not in namespaces:
                reasons.append(f"namespace {namespace} is not in auto.namespaces")
        if len(resources) > policy["max_resources"]:
            reasons.append(
                f"resource count {len(resources)} exceeds max_resources {policy['max_resources']}"
            )
        # No action-coverage refusal: scope_lists grants each non-human-review
        # target's actions intersected with the allowlist and never grants a
        # human-review action, so an omitted action is simply not signed.
    return list(dict.fromkeys(reasons))


# -- keys --------------------------------------------------------------------


def public_jwk(public_key: ec.EllipticCurvePublicKey) -> dict[str, str]:
    """Build the public JWK and its RFC 7638 thumbprint for the token's kid."""
    if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(public_key.curve, ec.SECP256R1):
        raise ValueError("scope signing requires an ECDSA P-256 key")
    jwk = ECAlgorithm.to_jwk(public_key, as_dict=True)
    thumbprint = hashlib.sha256(
        json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode()
    ).digest()
    return {
        **jwk,
        "use": "sig",
        "alg": "ES256",
        "kid": base64.urlsafe_b64encode(thumbprint).rstrip(b"=").decode(),
    }


def _create_file(path: Path, data: bytes, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def keygen(directory: str | Path) -> tuple[Path, Path]:
    """Create an ES256 key pair: private key PEM (0600) and a JWKS file for
    agentgateway and scope-check. Existing files are never overwritten."""
    out = Path(directory)
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    key_path, jwks_path = out / "key.pem", out / "jwks.json"
    _create_file(key_path, pem, 0o600)
    _create_file(jwks_path, (json.dumps({"keys": [public_jwk(key.public_key())]}, indent=2) + "\n").encode(), 0o644)
    return key_path, jwks_path


# -- issuing -----------------------------------------------------------------


def issue(
    bundle_dir: str | Path,
    policy: dict[str, Any],
    *,
    key_pem: bytes,
    issuer: str,
    audience: str,
    subject: str,
    approve: str | None = None,
    approve_actions: list[str] | None = None,
    audit_dir: str | Path | None = None,
    agent_id: str | None = None,
    agent_cert: bytes | None = None,
) -> tuple[str | None, dict[str, Any], dict[str, Any]]:
    """Verify the bundle, apply the policy, sign on approval. With
    ``agent_id`` (a SPIFFE ID) and the matching ``agent_cert`` PEM, the
    token is certificate-bound: ``cnf.x5t#S256`` is the RFC 8705
    thumbprint of that certificate, whose first SPIFFE URI SAN must equal
    ``agent_id``. Returns
    ``(token or None, audit record, claims)``; the audit record is written
    (0600) either way and never contains the token. ValueError on an
    unverifiable bundle or an unsafe audit directory."""
    # Absolute, but NOT resolved: the supplied path components go through
    # the verifier's O_NOFOLLOW walk, so a symlinked bundle directory is
    # refused instead of silently followed. '..' is refused outright:
    # abspath() would collapse 'link/..' lexically and drop a supplied
    # symlink component before the verifier ever sees it.
    if agent_cert is not None and agent_id is None:
        raise ValueError("--agent-cert needs --agent-id: a certificate alone binds nothing")
    if agent_id is not None:
        if not valid_spiffe_id(agent_id):
            raise ValueError("--agent-id must be a SPIFFE ID (spiffe://trust-domain/workload-path)")
        if not agent_cert:
            raise ValueError("--agent-id needs --agent-cert: the binding signs the certificate thumbprint")
        try:
            parsed_cert = parse_agent_cert(agent_cert)
            cert_spiffe = cert_spiffe_id(parsed_cert)
        except ValueError as error:
            raise ValueError(f"--agent-cert refused: {error}") from error
        if cert_spiffe != agent_id:
            raise ValueError(
                f"--agent-cert carries SPIFFE ID {cert_spiffe!r}, not the --agent-id {agent_id!r}"
            )
    supplied = Path(bundle_dir)
    if ".." in supplied.parts:
        raise ValueError("bundle path must not contain '..' components")
    bundle = Path(os.path.abspath(supplied))
    audit = Path(audit_dir) if audit_dir is not None else bundle.parent / "issued"
    if audit.resolve().is_relative_to(bundle):
        raise ValueError("the audit directory must never be inside the bundle")
    manifest, path_name, path_bytes, bundle_digest = verify_bundle(bundle)
    generation = manifest.get("generation")
    if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
        raise ValueError("manifest.json has no positive integer generation")
    # The nodes are parsed from the verified bytes in a private copy, never
    # from a re-resolved path (the fix_scope pattern).
    from .fix_scope import _read_nodes

    with tempfile.TemporaryDirectory(prefix="karto-issuer-") as work:
        copy = Path(work) / path_name
        copy.write_bytes(path_bytes)
        nodes = _read_nodes(copy)
    resources, actions = scope_lists(manifest, nodes, policy, approve_actions)
    now = int(time.time())
    claims = {
        "iss": issuer,
        "aud": audience,
        "sub": subject,
        "iat": now,
        "exp": now + policy["ttl_seconds"],
        "jti": uuid.uuid4().hex,
        "scope_id": manifest["scope_id"],
        "run_id": manifest["run_id"],
        "generation": generation,
        "bundle_digest": bundle_digest,
        "mode": policy["mode"],
        "resources": resources,
        "actions": actions,
    }
    if agent_id is not None:
        # RFC 8705 certificate binding; the checker compares it against the
        # client certificate the gateway verified over mTLS.
        claims["cnf"] = {"x5t#S256": cert_thumbprint_s256(parsed_cert)}
    reasons = decide(policy, manifest, resources, approve)
    if policy["mode"] == "manual":
        if not approve_actions:
            reasons.append("manual mode: at least one --approve-action is required")
        else:
            granted = {
                _action_selector(target, action)
                for target in actions for action in target["actions"]
            }
            for selection in sorted(set(approve_actions) - granted):
                reasons.append(f"manual mode: --approve-action {selection!r} is not grantable in this scope")
    token = None
    if not reasons:
        key = serialization.load_pem_private_key(key_pem, password=None)
        token = jwt.encode(
            claims, key, algorithm="ES256", headers={"kid": public_jwk(key.public_key())["kid"]}
        )
    record = {
        "jti": claims["jti"],
        "scope_id": claims["scope_id"],
        "run_id": claims["run_id"],
        "bundle_digest": bundle_digest,
        "mode": policy["mode"],
        "decision": "issued" if token is not None else "refused",
        "reasons": reasons,
        "claims_sha256": hashlib.sha256(
            json.dumps(claims, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
        "iat": claims["iat"],
        "exp": claims["exp"],
    }
    audit.mkdir(mode=0o700, parents=True, exist_ok=True)
    _create_file(
        audit / f"{claims['jti']}.json",
        (json.dumps(record, indent=2, sort_keys=True) + "\n").encode(),
        0o600,
    )
    return token, record, claims


def summary(claims: dict[str, Any]) -> str:
    """Summarize the read scope and selected action grants for stderr."""
    lines = [
        f"scope_id: {claims['scope_id']}",
        f"run: {claims['run_id']}  mode: {claims['mode']}  ttl: {claims['exp'] - claims['iat']}s",
        f"bundle digest: {claims['bundle_digest']}",
    ]
    if "cnf" in claims:
        lines.append(f"bound to agent certificate (x5t#S256): {claims['cnf']['x5t#S256']}")
    lines.append("resources (read scope):")
    for resource in claims["resources"]:
        where = f"{resource['namespace']}/{resource['name']}" if resource["namespace"] else resource["name"]
        lines.append(f"  - {resource['kind']} {where} ({resource['api_version'] or 'no apiVersion'})")
    lines.append("action targets (approved actions only):")
    for target in claims["actions"]:
        where = f"{target['namespace']}/{target['name']}" if target["namespace"] else target["name"]
        actions = ", ".join(target["actions"]) or "none"
        lines.append(f"  - {target['kind']} {where}: [{actions}]")
        if "pods" in target:
            lines.append(f"    restart may delete pods: {', '.join(target['pods'])}")
        if "repo" in target:
            lines.append(f"    repository: {target['repo']}  base branch: {target.get('base_branch', 'none')}")
        if "approved_paths" in target:
            lines.append(f"    revert_pr may write: {', '.join(target['approved_paths'])}")
    return "\n".join(lines)
