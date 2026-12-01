"""Prepare a container-safe, minified, flattened kubeconfig for the Compose ``k8s`` profile.

Reads the host kubeconfig strictly read-only, selects the active (or requested)
context, flattens accessible certificate/key/token files, rewrites loopback API
server addresses to ``host.docker.internal`` while preserving TLS verification
with ``tls-server-name`` (for Docker Desktop on macOS/Windows), rejects
exec/auth-provider plugins with an actionable message, and writes a 0600 copy
(optionally owned by uid/gid 65532 for ``kubernetes-mcp-server``). Never
modifies the source kubeconfig and never prints credential material.
"""

from __future__ import annotations

import argparse
import base64
import copy
import os
import shlex
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import yaml

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "0.0.0.0", "::1"})
DOCKER_HOST = "host.docker.internal"
CONNECTIONS_URL = "http://127.0.0.1:8765/#connections"

_CSafeLoader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class KubeconfigError(ValueError):
    """A kubeconfig cannot be prepared for the in-container MCP server."""


def _flatten_hint(ctx_name: str) -> str:
    quoted_ctx = shlex.quote(ctx_name)
    return (
        "Flatten only that context into a private 0600 temporary file on the host first:\n"
        "  tmp=$(mktemp) && chmod 0600 \"$tmp\"\n"
        f"  kubectl config view --context={quoted_ctx} --minify --raw --flatten > \"$tmp\"\n"
        "  KUBECONFIG_PATH=\"$tmp\" docker compose --profile k8s up\n"
        "  # Remove the temporary file once finished (it holds inline credentials): rm -f \"$tmp\""
    )


def _find_named(entries: Any, name: str, kind: str) -> dict[str, Any]:
    if not isinstance(entries, list):
        raise KubeconfigError(f"kubeconfig has no {kind} list")
    for item in entries:
        if isinstance(item, dict) and item.get("name") == name:
            inner = item.get(kind)
            if isinstance(inner, dict):
                return inner
            return {}
    available = [
        str(item["name"])
        for item in entries
        if isinstance(item, dict) and item.get("name")
    ]
    suffix = f" (available: {', '.join(available)})" if available else ""
    raise KubeconfigError(f"{kind} {name!r} was not found in kubeconfig{suffix}")


def _resolve_external_file(raw_path: str, base_dir: Path | None) -> Path:
    path = Path(raw_path).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = base_dir / path
    return path


def _inline_b64(
    mapping: dict[str, Any],
    file_key: str,
    data_key: str,
    base_dir: Path | None,
    *,
    ctx_name: str,
) -> None:
    if mapping.get(data_key) or not mapping.get(file_key):
        mapping.pop(file_key, None) if mapping.get(data_key) else None
        return
    raw_path = mapping[file_key]
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise KubeconfigError(f"kubeconfig field {file_key!r} must be a non-empty file path")
    resolved = _resolve_external_file(raw_path, base_dir)
    try:
        content = resolved.read_bytes()
    except OSError:
        raise KubeconfigError(
            f"kubeconfig references external file {raw_path!r} ({file_key}), "
            f"which is not accessible inside the container. {_flatten_hint(ctx_name)}"
        ) from None
    mapping[data_key] = base64.b64encode(content).decode("ascii")
    del mapping[file_key]


def _inline_token_file(user: dict[str, Any], base_dir: Path | None, *, ctx_name: str) -> None:
    if user.get("token") or not user.get("tokenFile"):
        user.pop("tokenFile", None) if user.get("token") else None
        return
    raw_path = user["tokenFile"]
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise KubeconfigError("kubeconfig field 'tokenFile' must be a non-empty file path")
    resolved = _resolve_external_file(raw_path, base_dir)
    try:
        token = resolved.read_text(encoding="utf-8").strip()
    except OSError:
        raise KubeconfigError(
            f"kubeconfig references external tokenFile {raw_path!r}, "
            f"which is not accessible inside the container. {_flatten_hint(ctx_name)}"
        ) from None
    user["token"] = token
    del user["tokenFile"]


def _check_auth_plugins(ctx_name: str, user: dict[str, Any]) -> None:
    exec_cfg = user.get("exec")
    if exec_cfg:
        cmd_label = "unknown"
        if isinstance(exec_cfg, dict) and exec_cfg.get("command"):
            # Only the command basename, never args or env (may hold credentials).
            cmd_label = Path(str(exec_cfg["command"])).name
        raise KubeconfigError(
            f"context {ctx_name!r} uses an exec credential plugin ({cmd_label}); "
            "in-container auth plugins (common on EKS, GKE and AKS) are not supported "
            "because the container does not have host CLI binaries or cloud credentials. "
            "Run kubernetes-mcp-server natively on your host and set its URL on the "
            f"Connections page ({CONNECTIONS_URL})."
        )
    auth_provider = user.get("auth-provider")
    if auth_provider:
        provider_label = "unknown"
        if isinstance(auth_provider, dict) and auth_provider.get("name"):
            provider_label = str(auth_provider["name"])
        raise KubeconfigError(
            f"context {ctx_name!r} uses an auth-provider plugin ({provider_label}); "
            "in-container auth plugins are not supported. Run kubernetes-mcp-server "
            "natively on your host and set its URL on the Connections page "
            f"({CONNECTIONS_URL})."
        )


def rewrite_server(cluster: dict[str, Any]) -> tuple[str, str, str | None]:
    """Rewrite a loopback cluster server to ``host.docker.internal`` in place.

    Returns ``(original_server, final_server, tls_server_name)``.
    """
    server = cluster.get("server")
    if not isinstance(server, str) or not server.strip():
        raise KubeconfigError("selected cluster has no server URL")
    original = server.strip()
    parts = urlsplit(original)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise KubeconfigError(f"selected cluster server {original!r} is not a valid http(s) URL")
    try:
        port = parts.port
    except ValueError:
        raise KubeconfigError(f"selected cluster server {original!r} has an invalid port") from None
    hostname = parts.hostname.lower()
    if hostname in LOCAL_HOSTS:
        netloc = f"{DOCKER_HOST}:{port}" if port is not None else DOCKER_HOST
        rewritten = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        cluster["server"] = rewritten
        if (
            parts.scheme.lower() == "https"
            and not cluster.get("tls-server-name")
            and not cluster.get("insecure-skip-tls-verify")
        ):
            cluster["tls-server-name"] = hostname
    else:
        cluster["server"] = original
    tls_name = cluster.get("tls-server-name")
    return original, cluster["server"], str(tls_name) if tls_name else None


def prepare_kubeconfig_dict(
    data: Any,
    *,
    context: str | None = None,
    base_dir: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Minify, flatten and rewrite one context from a parsed kubeconfig mapping.

    Returns ``(prepared_kubeconfig, summary)`` where ``summary`` contains only
    non-sensitive routing metadata.
    """
    if not isinstance(data, dict):
        raise KubeconfigError("kubeconfig must be a YAML mapping")
    selected_context = (context or "").strip() or str(data.get("current-context") or "").strip()
    if not selected_context:
        contexts = [
            str(item["name"])
            for item in (data.get("contexts") or [])
            if isinstance(item, dict) and item.get("name")
        ]
        hint = f" (available: {', '.join(contexts)})" if contexts else ""
        raise KubeconfigError(
            f"kubeconfig has no current-context and KUBE_CONTEXT is not set{hint}"
        )

    ctx_obj = copy.deepcopy(_find_named(data.get("contexts"), selected_context, "context"))
    cluster_name = ctx_obj.get("cluster")
    if not isinstance(cluster_name, str) or not cluster_name:
        raise KubeconfigError(f"context {selected_context!r} has no cluster")
    cluster = copy.deepcopy(_find_named(data.get("clusters"), cluster_name, "cluster"))

    user_name = ctx_obj.get("user")
    user: dict[str, Any] = {}
    if isinstance(user_name, str) and user_name:
        user = copy.deepcopy(_find_named(data.get("users"), user_name, "user"))

    # Fail fast on unsupported auth plugins before reading any external files.
    _check_auth_plugins(selected_context, user)

    _inline_b64(
        cluster,
        "certificate-authority",
        "certificate-authority-data",
        base_dir,
        ctx_name=selected_context,
    )
    _inline_b64(
        user,
        "client-certificate",
        "client-certificate-data",
        base_dir,
        ctx_name=selected_context,
    )
    _inline_b64(
        user,
        "client-key",
        "client-key-data",
        base_dir,
        ctx_name=selected_context,
    )
    _inline_token_file(user, base_dir, ctx_name=selected_context)

    original_server, final_server, tls_server_name = rewrite_server(cluster)

    prepared: dict[str, Any] = {
        "apiVersion": data.get("apiVersion") or "v1",
        "kind": data.get("kind") or "Config",
        "current-context": selected_context,
        "clusters": [{"name": cluster_name, "cluster": cluster}],
        "contexts": [{"name": selected_context, "context": ctx_obj}],
        "users": [{"name": user_name, "user": user}] if user_name else [],
    }
    summary = {
        "context": selected_context,
        "cluster": cluster_name,
        "original_server": original_server,
        "server": final_server,
        "tls_server_name": tls_server_name,
    }
    return prepared, summary


def prepare_kubeconfig_file(
    source: str | Path,
    destination: str | Path,
    *,
    context: str | None = None,
    uid: int | None = None,
    gid: int | None = None,
) -> dict[str, Any]:
    """Read ``source`` read-only and atomically write a 0600 prepared copy to ``destination``."""
    src = Path(source)
    dst = Path(destination)
    if src.is_dir():
        raise KubeconfigError(
            f"kubeconfig path {src} is a directory (is ~/.kube/config missing? "
            "Set KUBECONFIG_PATH to your kubeconfig file)"
        )
    if not src.exists():
        raise KubeconfigError(
            f"kubeconfig file {src} was not found (set KUBECONFIG_PATH to your kubeconfig file)"
        )
    try:
        raw_text = src.read_text(encoding="utf-8")
    except OSError as exc:
        raise KubeconfigError(f"could not read kubeconfig {src}: {exc.strerror or exc}") from None
    try:
        data = yaml.load(raw_text, Loader=_CSafeLoader)
    except yaml.YAMLError as exc:
        # Never embed str(exc): PyYAML's pure-Python SafeLoader renders input
        # snippets that can echo credentials or tokens. Report line/column only.
        mark = getattr(exc, "problem_mark", None)
        line = getattr(mark, "line", None)
        column = getattr(mark, "column", None)
        loc = f" (line {line + 1}, column {column + 1})" if isinstance(line, int) and isinstance(column, int) else ""
        raise KubeconfigError(f"kubeconfig {src} is not valid YAML{loc}") from None

    prepared, summary = prepare_kubeconfig_dict(data, context=context, base_dir=src.parent)

    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".kubeconfig-", dir=dst.parent)
    tmp_path = Path(tmp_name)
    try:
        # Restrict permissions before writing any certificate or token material.
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            yaml.safe_dump(prepared, handle, sort_keys=False)
            handle.flush()
            os.fsync(handle.fileno())
        if uid is not None or gid is not None:
            target_uid = uid if uid is not None else -1
            target_gid = gid if gid is not None else -1
            os.chown(tmp_path, target_uid, target_gid)
            os.chown(dst.parent, target_uid, target_gid)
            os.chmod(dst.parent, 0o700)
        os.replace(tmp_path, dst)
        os.chmod(dst, 0o600)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m karto.kubeconfig",
        description="Flatten and rewrite a local kubeconfig for the Compose k8s profile.",
    )
    parser.add_argument("--in", dest="source", default="/in/kubeconfig", help="read-only source kubeconfig")
    parser.add_argument("--out", dest="destination", default="/out/config", help="output kubeconfig path")
    parser.add_argument("--context", default=None, help="context override (default: $KUBE_CONTEXT or current-context)")
    parser.add_argument("--uid", type=int, default=None, help="owner uid for output file and directory")
    parser.add_argument("--gid", type=int, default=None, help="owner gid for output file and directory")
    args = parser.parse_args(argv)

    context = args.context if args.context is not None else os.environ.get("KUBE_CONTEXT")
    try:
        summary = prepare_kubeconfig_file(
            args.source,
            args.destination,
            context=context,
            uid=args.uid,
            gid=args.gid,
        )
    except (KubeconfigError, OSError) as exc:
        print(f"kubeconfig-prep: {exc}", file=sys.stderr, flush=True)
        return 1

    tls_note = f" (tls-server-name={summary['tls_server_name']})" if summary["tls_server_name"] else ""
    print(
        f"kubeconfig-prep: context {summary['context']!r} -> {summary['server']}{tls_note}",
        file=sys.stderr,
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
