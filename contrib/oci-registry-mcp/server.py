"""Read-only MCP server for an OCI image registry (Zot, or any OCI Distribution API).

Two read tools return records the mapper can key: `list_image_tags` gives
{repository, tag} per tag, and `get_image_info` resolves one repository:tag to
its manifest digest, manifest media type, creation time and the two OCI
provenance labels (`org.opencontainers.image.revision` and `.source`) from the
image config. Only those two labels leave the server; the rest of the config
(env, commands, layer digests) is never returned. Stdio by default, or
Streamable HTTP at /mcp behind an optional bearer token.

Configuration (environment):
  OCI_REGISTRY_URL     registry base URL, e.g. https://registry.example.com
  OCI_USERNAME         optional basic-auth user for the registry
  OCI_PASSWORD         optional basic-auth password for the registry
  OCI_CA_FILE          optional PEM CA bundle for registry TLS
  MCP_OCI_REGISTRY_SERVER_TOKEN  optional exact bearer token for --http
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, TokenVerifier

# The only image-config labels that leave this server.
PROVENANCE_LABELS = ("org.opencontainers.image.revision", "org.opencontainers.image.source")
MANIFEST_ACCEPT = "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
MAX_OUTPUT = 8 * 1024 * 1024
MAX_TAGS = 1000
# OCI Distribution reference grammar: lowercase repository name components
# separated by `.`, `_`, `__` or runs of `-`, joined by `/`; tags are the
# documented tag charset. They become URL path segments, so anything else is
# refused before the request is built. The registry host is in OCI_REGISTRY_URL,
# never here.
_COMPONENT = r"[a-z0-9]+(?:(?:__|[._]|-+)[a-z0-9]+)*"
REPOSITORY = re.compile(rf"{_COMPONENT}(?:/{_COMPONENT})*")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class BearerToken(TokenVerifier):
    def __init__(self, expected: str):
        super().__init__()
        self.expected = expected.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        if not hmac.compare_digest(token.encode(), self.expected):
            return None
        return AccessToken(token=token, client_id="oci-registry-reader", scopes=[])


def _origin(url: str) -> tuple[str, str, int]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    default_port = 443 if scheme == "https" else 80
    return scheme, (parts.hostname or "").lower(), parts.port or default_port


class _RegistryRedirects(urllib.request.HTTPRedirectHandler):
    """Credentials stay on the origin they were made for: a cross-origin
    redirect is followed without them, and an https -> http downgrade is
    refused."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if _origin(newurl) != _origin(req.full_url):
            if _origin(req.full_url)[0] == "https" and _origin(newurl)[0] != "https":
                raise ValueError("registry read refused: redirect downgrades https")
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is not None:
                redirected.headers.pop("Authorization", None)
                redirected.unredirected_hdrs.pop("Authorization", None)
            return redirected
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch(path: str, accept: str = "") -> tuple[dict, bytes]:
    base = os.environ.get("OCI_REGISTRY_URL", "").rstrip("/")
    if not base:
        raise ValueError("OCI_REGISTRY_URL is not set")
    headers = {"Accept": accept} if accept else {}
    username, password = os.environ.get("OCI_USERNAME", ""), os.environ.get("OCI_PASSWORD", "")
    if username and password:
        credential = base64.b64encode(f"{username}:{password}".encode()).decode()
        headers["Authorization"] = "Basic " + credential
    request = urllib.request.Request(base + path, headers=headers)
    context = ssl.create_default_context(cafile=os.environ.get("OCI_CA_FILE") or None)
    opener = urllib.request.build_opener(
        _RegistryRedirects(), urllib.request.HTTPSHandler(context=context)
    )
    try:
        with opener.open(request, timeout=30) as response:
            body = response.read(MAX_OUTPUT + 1)
            if len(body) > MAX_OUTPUT:
                raise ValueError("registry read failed: response too large")
            return dict(response.headers), body
    except urllib.error.HTTPError as error:
        raise ValueError(f"registry read failed with status {error.code}") from None
    except (urllib.error.URLError, TimeoutError):
        raise ValueError("registry read failed: registry unreachable") from None


def _instant(value: object) -> str | None:
    """Second-precision UTC, or None when the config has no usable timestamp."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def image_record(repository: str, tag: str) -> dict:
    headers, body = _fetch(f"/v2/{repository}/manifests/{tag}", MANIFEST_ACCEPT)
    manifest = json.loads(body)
    if not isinstance(manifest, dict) or "config" not in manifest:
        raise ValueError("reference is not a single-platform image manifest")
    digest = headers.get("Docker-Content-Digest", "")
    if not DIGEST.fullmatch(digest):
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
    media_type = manifest.get("mediaType") or headers.get("Content-Type", "")
    config_digest = manifest["config"].get("digest", "") if isinstance(manifest["config"], dict) else ""
    if not DIGEST.fullmatch(config_digest):
        raise ValueError("manifest config digest must be a sha256 digest")
    _, config_body = _fetch(f"/v2/{repository}/blobs/{config_digest}")
    config = json.loads(config_body)
    labels = (config.get("config") or {}).get("Labels") or {}
    return {
        "repository": repository,
        "tag": tag,
        "digest": digest,
        "media_type": media_type,
        "created": _instant(config.get("created")),
        "labels": {name: labels[name] for name in PROVENANCE_LABELS if labels.get(name)},
    }


def create_server() -> FastMCP:
    token = os.environ.get("MCP_OCI_REGISTRY_SERVER_TOKEN")
    if token is not None and (not token.strip() or token != token.strip()):
        raise ValueError("MCP_OCI_REGISTRY_SERVER_TOKEN must be non-empty with no surrounding whitespace")
    mcp = FastMCP("oci-registry-read-only", auth=BearerToken(token) if token is not None else None)

    @mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True})
    def list_image_tags(repository: str, limit: int = 100) -> list[dict]:
        """List the tags of one repository as {repository, tag} records, at most limit (1-1000); a truncation note is the last record when more tags exist."""
        if not REPOSITORY.fullmatch(repository or ""):
            raise ValueError("repository must be a lowercase OCI repository name like org/name")
        if not 1 <= limit <= MAX_TAGS:
            raise ValueError(f"limit must be between 1 and {MAX_TAGS}")
        _, body = _fetch(f"/v2/{repository}/tags/list")
        tags = sorted(json.loads(body).get("tags") or [])
        records = [{"repository": repository, "tag": tag} for tag in tags[:limit]]
        if len(tags) > limit:
            records.append({
                "repository": repository,
                "note": f"showing {limit} of {len(tags)} tags; raise limit (max {MAX_TAGS})",
            })
        return records

    @mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True})
    def get_image_info(repository: str, tag: str) -> dict:
        """Resolve repository:tag to one record: manifest digest and media type, creation time and the OCI revision/source labels."""
        if not REPOSITORY.fullmatch(repository or ""):
            raise ValueError("repository must be a lowercase OCI repository name like org/name")
        if not TAG.fullmatch(tag or ""):
            raise ValueError("tag must be a registry tag")
        return image_record(repository, tag)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only OCI registry MCP server")
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--http", action="store_true")
    transport.add_argument("--stdio", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8084)
    args = parser.parse_args()
    if not args.http and "MCP_OCI_REGISTRY_SERVER_TOKEN" in os.environ:
        parser.error("bearer authentication requires --http; stdio has no Authorization header")
    mcp = create_server()
    if args.http:
        mcp.run(transport="http", host=args.host, port=args.port, stateless_http=True, show_banner=False)
    else:
        mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
