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

TTL_CAP = 900
ALWAYS_DENIED = frozenset({"Secret"})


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


def _str_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"policy {label} must be a list of strings")
    return list(value)


def load_policy(path: str | Path) -> dict[str, Any]:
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
            "actions": _str_list(auto.get("actions"), "auto.actions"),
        }
    return policy


def path_resources(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
        actions = []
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
    return list(dict.fromkeys(reasons))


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
    # Absolute, but NOT resolved: the supplied path components go through
    # the verifier's O_NOFOLLOW walk, so a symlinked bundle directory is
    # refused instead of silently followed. '..' is refused outright:
    # abspath() would collapse 'link/..' lexically and drop a supplied
    # symlink component before the verifier ever sees it.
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
