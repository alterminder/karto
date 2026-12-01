"""Pinned agentgateway v1.7.0 binary resolution, verification and split-route config.

The download pins match ``examples/agentgateway/run.py`` (official v1.7.0 release
binaries for Darwin arm64 and Linux amd64/arm64, verified against fixed SHA-256
digests committed in this repo before writing or executing).
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.request import urlopen

VERSION = "1.7.0"
SHA256 = {
    "agentgateway-darwin-arm64": "34bfc961d0e459d0f89103100e61730d4b5d8e2151c851d33cd034a126eb2bfe",
    "agentgateway-linux-amd64": "1b2fc01a2de29ca113bbb6258b5cae7b1eb3c724071c09d687a449132f2f42f8",
    "agentgateway-linux-arm64": "85724a15dc9f5179fb6e2fd85b0ba2d4fea56dd289abb8bf8fefadc3bea8b89e",
}
COARSE_RULE = (
    'has(jwt.scope_id) && mcp.tool.target == "kubernetes" && '
    'mcp.tool.name in ["pods_get", "resources_get", "events_list", "pods_delete"]'
)


def user_cache_dir() -> Path:
    """Per-user cache directory for checksum-verified agentgateway binaries."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "karto" / "agentgateway" / f"v{VERSION}"


def platform_asset() -> str | None:
    """Official release asset name for this OS/arch, or None if unsupported."""
    system = platform.system().lower()
    machine = {
        "arm64": "arm64",
        "aarch64": "arm64",
        "x86_64": "amd64",
        "amd64": "amd64",
    }.get(platform.machine().lower())
    if not machine:
        return None
    asset = f"agentgateway-{system}-{machine}"
    return asset if asset in SHA256 else None


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_version(binary: Path) -> None:
    try:
        raw = subprocess.check_output([str(binary), "--version"], text=True, timeout=15)
        info = json.loads(raw)
    except Exception as exc:
        raise RuntimeError(f"failed to run agentgateway binary {binary}: {exc}") from exc
    found = info.get("version") if isinstance(info, dict) else None
    if found != VERSION:
        raise RuntimeError(f"expected agentgateway {VERSION}, got {found!r} ({binary})")


def resolve_binary(
    *,
    flag: str = "--fixer",
    cache_dir: Path | None = None,
    stream: Any = None,
) -> str:
    """Locate or download the pinned agentgateway v1.7.0 binary.

    Order:
    1. ``AGENTGATEWAY_BINARY`` env var (skips download; version checked).
    2. Cached binary in the user cache dir (re-verified against fixed SHA-256).
    3. Official GitHub release download verified against fixed SHA-256 before
       writing to the cache dir.
    """
    out = sys.stdout if stream is None else stream
    override = os.environ.get("AGENTGATEWAY_BINARY")
    if override:
        binary = Path(override).expanduser()
        if not binary.is_file():
            raise RuntimeError(
                f"AGENTGATEWAY_BINARY points to a missing file ({binary}) required by {flag}"
            )
        resolved = binary.resolve()
        _check_version(resolved)
        print(
            f"Using agentgateway v{VERSION} from AGENTGATEWAY_BINARY: {resolved}",
            file=out,
            flush=True,
        )
        return str(resolved)

    asset = platform_asset()
    if asset is None:
        raise RuntimeError(
            f"Unsupported platform ({platform.system()} {platform.machine()}) for "
            f"automatic agentgateway v{VERSION} download with {flag}; supported "
            f"platforms are Darwin arm64 and Linux amd64/arm64. Install agentgateway "
            f"v{VERSION} manually and set AGENTGATEWAY_BINARY=/path/to/agentgateway."
        )

    expected = SHA256[asset]
    target_dir = cache_dir if cache_dir is not None else user_cache_dir()
    cached = target_dir / asset
    if cached.is_file() and _file_sha256(cached) == expected:
        if not os.access(cached, os.X_OK):
            cached.chmod(0o700)
        print(f"Using cached agentgateway v{VERSION}: {cached}", file=out, flush=True)
        return str(cached)

    url = f"https://github.com/agentgateway/agentgateway/releases/download/v{VERSION}/{asset}"
    print(f"Downloading agentgateway v{VERSION}: {url}", file=out, flush=True)
    with urlopen(url, timeout=120) as response:
        content = response.read()
    actual = hashlib.sha256(content).hexdigest()
    if actual != expected:
        raise RuntimeError(
            f"official agentgateway v{VERSION} binary checksum mismatch "
            f"(got {actual}, expected {expected})"
        )

    target_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{asset}-", dir=target_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        tmp_path.chmod(0o700)
        os.replace(tmp_path, cached)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    print(
        f"Cached verified agentgateway v{VERSION} at {cached} (sha256={actual[:12]}…)",
        file=out,
        flush=True,
    )
    return str(cached)


def build_scoped_gateway_config(
    *,
    gateway_port: int,
    stub_port: int,
    authz_port: int,
    jwks_path: str | Path,
    issuer: str,
    audience: str,
    route_prefix: str = "/scoped/mcp",
    coarse_rule: str = COARSE_RULE,
) -> dict[str, Any]:
    """Homelab #314 split-route agentgateway v1.7.0 config on loopback only.

    POST gets ``x-scope-check-mode: metadata`` + fail-closed ``directResponse``
    so refused ``tools/call`` requests answer HTTP 200 JSON-RPC ``-32001``
    without tearing down the MCP session. Non-POST (GET SSE stream, DELETE
    session end) takes a plain fail-closed ``extAuthz`` route over the SAME
    shared named backend so GET headers flush immediately.
    """
    jwt_auth = {
        "mode": "strict",
        "issuer": issuer,
        "audiences": [audience],
        "jwks": {"file": str(jwks_path)},
    }
    mcp_authz = {"rules": [coarse_rule]}
    token_header = {"x-scope-token": "jwt.rawToken.unredacted()"}
    post_policies = {
        "jwtAuth": jwt_auth,
        "mcpAuthorization": mcp_authz,
        "extAuthz": {
            "host": f"127.0.0.1:{authz_port}",
            "protocol": {
                "http": {
                    "addRequestHeaders": {
                        **token_header,
                        "x-scope-check-mode": "'metadata'",
                    },
                    "metadata": {
                        "allow": "json(response.body).allow",
                        "denyBody": "json(response.body).denyBody",
                    },
                }
            },
            "includeRequestBody": {"maxRequestBytes": 65536},
            "failureMode": "deny",
        },
        "requestHeaderModifier": {"remove": ["x-scope-check-mode"]},
        "directResponse": {
            "conditional": [
                {
                    "condition": (
                        "has(extauthz.allow) && type(extauthz.allow) == bool "
                        "&& extauthz.allow == false && has(extauthz.denyBody) "
                        "&& type(extauthz.denyBody) == string && extauthz.denyBody != ''"
                    ),
                    "status": 200,
                    "headers": {"content-type": "'application/json'"},
                    "bodyExpression": "extauthz.denyBody",
                },
                {
                    "condition": (
                        "!(has(extauthz.allow) && type(extauthz.allow) == bool "
                        "&& extauthz.allow == true)"
                    ),
                    "status": 403,
                    "body": "forbidden",
                },
            ]
        },
    }
    protocol_policies = {
        "jwtAuth": jwt_auth,
        "mcpAuthorization": mcp_authz,
        "extAuthz": {
            "host": f"127.0.0.1:{authz_port}",
            "protocol": {"http": {"addRequestHeaders": dict(token_header)}},
            "includeRequestBody": {"maxRequestBytes": 65536},
            "failureMode": "deny",
        },
        "requestHeaderModifier": {"remove": ["x-scope-check-mode"]},
    }
    backend_ref = {"backend": "scoped-mcp"}
    return {
        "config": {"adminAddr": "off", "statsAddr": "off", "readinessAddr": "off"},
        "gateways": {
            "karto": {"port": gateway_port, "bindAddress": "127.0.0.1"},
        },
        "backends": [
            {
                "name": "scoped-mcp",
                "mcp": {
                    "prefixMode": "always",
                    "failureMode": "failClosed",
                    "targets": [
                        {
                            "name": "kubernetes",
                            "mcp": {"host": f"http://127.0.0.1:{stub_port}/mcp"},
                        }
                    ],
                },
            }
        ],
        "routes": [
            {
                "gateways": ["karto"],
                "matches": [{"path": {"pathPrefix": route_prefix}, "method": "POST"}],
                "policies": post_policies,
                "backends": [backend_ref],
            },
            {
                "gateways": ["karto"],
                "matches": [{"path": {"pathPrefix": route_prefix}}],
                "policies": protocol_policies,
                "backends": [backend_ref],
            },
        ],
    }
