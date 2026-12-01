"""The user-run read-only registry server (contrib/oci-registry-mcp) against a
fake OCI Distribution API: identified records in the captured fixture shape,
basic auth, bounded refusals."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

ROOT = Path(__file__).resolve().parents[1]
REPO = "demo/app"
TAG = "capture"
REVISION = "0123456789abcdef0123456789abcdef01234567"
SOURCE = "https://example.invalid/demo/app"

MANIFEST = json.dumps({
    "schemaVersion": 2,
    "mediaType": "application/vnd.oci.image.manifest.v1+json",
    "config": {
        "mediaType": "application/vnd.oci.image.config.v1+json",
        "digest": "sha256:" + "c" * 64,
        "size": 123,
    },
    "layers": [],
}).encode()
CONFIG = json.dumps({
    "created": "2026-11-18T05:40:43.123456789Z",
    "architecture": "amd64",
    "os": "linux",
    "config": {"Labels": {
        "org.opencontainers.image.revision": REVISION,
        "org.opencontainers.image.source": SOURCE,
        "internal.team-token": "never-leaves",
    }},
}).encode()
MANIFEST_DIGEST = "sha256:" + hashlib.sha256(MANIFEST).hexdigest()


class FakeRegistry:
    """One throwaway OCI Distribution API in a thread; records request headers."""

    def __init__(self):
        self.headers = {}
        self.requests: list[tuple[str, dict]] = []
        registry = self
        self.routes = {
            f"/v2/{REPO}/tags/list": (200, {}, json.dumps({"name": REPO, "tags": [TAG]}).encode()),
            f"/v2/{REPO}/manifests/{TAG}": (200, {"Docker-Content-Digest": MANIFEST_DIGEST}, MANIFEST),
            f"/v2/{REPO}/blobs/sha256:{'c' * 64}": (200, {}, CONFIG),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                registry.headers = dict(self.headers)
                registry.requests.append((self.path, dict(self.headers)))
                status, extra, body = registry.routes.get(self.path, (404, {}, b""))
                self.send_response(status)
                for name, value in extra.items():
                    self.send_header(name, value)
                if body:
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def registry(monkeypatch):
    fake = FakeRegistry()
    monkeypatch.setenv("OCI_REGISTRY_URL", fake.url)
    for name in ("OCI_USERNAME", "OCI_PASSWORD", "OCI_CA_FILE", "MCP_OCI_REGISTRY_SERVER_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    yield fake
    fake.close()


@pytest.fixture
def server_module():
    path = ROOT / "contrib/oci-registry-mcp/server.py"
    assert path.exists(), "standalone read-only registry server is not implemented"
    spec = importlib.util.spec_from_file_location("oci_registry_server", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def call(module, tool, **arguments):
    async def run():
        async with Client(module.create_server()) as client:
            return await client.call_tool(tool, arguments)
    return asyncio.run(run())


def test_tools_return_identified_records_in_the_captured_shape(server_module, registry):
    tags = call(server_module, "list_image_tags", repository=REPO).data
    assert tags == [{"repository": REPO, "tag": TAG}]
    info = call(server_module, "get_image_info", repository=REPO, tag=TAG).data
    assert info["repository"] == REPO and info["tag"] == TAG
    # The manifest digest, not the config digest ocireg-mcp reports.
    assert info["digest"] == MANIFEST_DIGEST
    assert info["media_type"] == "application/vnd.oci.image.manifest.v1+json"
    assert info["created"] == "2026-11-18T05:40:43Z"  # fractional seconds normalised
    assert info["labels"] == {
        "org.opencontainers.image.revision": REVISION,
        "org.opencontainers.image.source": SOURCE,
    }
    # Same record shape as the committed replay fixtures (values differ).
    for tool, record in (("list_image_tags", tags[0]), ("get_image_info", info)):
        fixture = json.loads((ROOT / "fixtures/registry" / f"{tool}.json").read_text())
        captured = json.loads(fixture["content"][0]["text"])
        captured = captured[0] if isinstance(captured, list) else captured
        assert sorted(record) == sorted(captured)
        assert sorted(record.get("labels", {})) == sorted(captured.get("labels", {}))


def test_registry_reads_send_basic_auth_and_are_read_only(server_module, registry, monkeypatch):
    monkeypatch.setenv("OCI_USERNAME", "publisher")
    monkeypatch.setenv("OCI_PASSWORD", "not-a-real-secret")
    call(server_module, "list_image_tags", repository=REPO)
    assert registry.headers["Authorization"].startswith("Basic ")

    async def names():
        async with Client(server_module.create_server()) as client:
            tools = await client.list_tools()
            return {tool.name: tool.annotations for tool in tools}
    annotations = asyncio.run(names())
    assert set(annotations) == {"list_image_tags", "get_image_info"}
    for hints in annotations.values():
        assert hints.read_only_hint is True and hints.destructive_hint is False


def test_unknown_references_and_unsafe_names_are_refused_bounded(server_module, registry):
    for tool, arguments, bounded in (
        ("list_image_tags", {"repository": "demo/other"}, "registry read failed with status 404"),
        ("get_image_info", {"repository": REPO, "tag": "missing"}, "registry read failed with status 404"),
        # Validation runs before any request and never echoes the value.
        ("list_image_tags", {"repository": "../etc/passwd"}, "repository must be a lowercase OCI repository name"),
        ("get_image_info", {"repository": REPO, "tag": "a b?x"}, "tag must be a registry tag"),
    ):
        with pytest.raises(ToolError) as raised:
            call(server_module, tool, **arguments)
        assert bounded in str(raised.value)
        assert "etc/passwd" not in str(raised.value)


def test_basic_auth_is_not_forwarded_to_another_host_on_redirect(server_module, registry, monkeypatch):
    victim = FakeRegistry()
    try:
        registry.routes[f"/v2/{REPO}/tags/list"] = (
            307, {"Location": victim.url + "/steal"}, b"",
        )
        victim.routes["/steal"] = (200, {}, json.dumps({"name": REPO, "tags": []}).encode())
        monkeypatch.setenv("OCI_USERNAME", "publisher")
        monkeypatch.setenv("OCI_PASSWORD", "not-a-real-secret")
        call(server_module, "list_image_tags", repository=REPO)
        forwarded = [headers for path, headers in victim.requests if path == "/steal"]
        assert forwarded and all("Authorization" not in headers for headers in forwarded)
    finally:
        victim.close()


def test_same_origin_redirect_keeps_basic_auth(server_module, registry, monkeypatch):
    registry.routes[f"/v2/{REPO}/tags/list"] = (307, {"Location": "/redirected"}, b"")
    registry.routes["/redirected"] = (200, {}, json.dumps({"name": REPO, "tags": [TAG]}).encode())
    monkeypatch.setenv("OCI_USERNAME", "publisher")
    monkeypatch.setenv("OCI_PASSWORD", "not-a-real-secret")
    call(server_module, "list_image_tags", repository=REPO)
    assert registry.requests[-1][0] == "/redirected"
    assert registry.requests[-1][1]["Authorization"].startswith("Basic ")


def test_https_downgrade_redirect_is_refused(server_module):
    import urllib.request

    handler = server_module._RegistryRedirects()
    request = urllib.request.Request("https://registry.invalid/v2/x/tags/list")
    with pytest.raises(ValueError, match="redirect"):
        handler.redirect_request(
            request, None, 307, "", {}, "http://registry.invalid/v2/x/tags/list"
        )


def test_oversized_registry_responses_are_refused(server_module, registry):
    registry.routes[f"/v2/{REPO}/tags/list"] = (
        200, {}, b"x" * (server_module.MAX_OUTPUT + 1),
    )
    with pytest.raises(ToolError) as raised:
        call(server_module, "list_image_tags", repository=REPO)
    assert "too large" in str(raised.value)


def test_tag_lists_are_capped_with_a_truncation_note(server_module, registry):
    tags = [f"v1.{minor}.0" for minor in range(1500)]
    registry.routes[f"/v2/{REPO}/tags/list"] = (
        200, {}, json.dumps({"name": REPO, "tags": tags}).encode(),
    )
    records = call(server_module, "list_image_tags", repository=REPO).data
    assert len(records) == 101  # the default limit plus the truncation note
    assert all("tag" in record for record in records[:-1])
    assert "tag" not in records[-1] and "1500" in records[-1]["note"]
    records = call(server_module, "list_image_tags", repository=REPO, limit=5).data
    assert len(records) == 6 and records[5]["note"].startswith("showing 5 of 1500")
    for limit in (0, 1001):
        with pytest.raises(ToolError, match="limit"):
            call(server_module, "list_image_tags", repository=REPO, limit=limit)
    # A short list is returned whole, without a note.
    registry.routes[f"/v2/{REPO}/tags/list"] = (
        200, {}, json.dumps({"name": REPO, "tags": [TAG]}).encode(),
    )
    records = call(server_module, "list_image_tags", repository=REPO).data
    assert records == [{"repository": REPO, "tag": TAG}]


def test_malformed_registry_payloads_are_refused_bounded(server_module, registry):
    # A JSON list is not a manifest, and an unvalidated digest must never
    # become a URL path segment.
    registry.routes[f"/v2/{REPO}/manifests/{TAG}"] = (200, {}, b"[1, 2, 3]")
    with pytest.raises(ToolError, match="manifest"):
        call(server_module, "get_image_info", repository=REPO, tag=TAG)
    evil = json.loads(MANIFEST)
    evil["config"]["digest"] = "../../blobs/steal"
    registry.routes[f"/v2/{REPO}/manifests/{TAG}"] = (
        200, {"Docker-Content-Digest": "javascript:"}, json.dumps(evil).encode(),
    )
    with pytest.raises(ToolError) as raised:
        call(server_module, "get_image_info", repository=REPO, tag=TAG)
    assert "manifest" in str(raised.value) or "digest" in str(raised.value)
    assert not any(path.endswith("/steal") for path, _ in registry.requests)
    # Registry-supplied digests must look like sha256 digests.
    registry.routes[f"/v2/{REPO}/manifests/{TAG}"] = (
        200, {"Docker-Content-Digest": "sha256:" + "z" * 64}, MANIFEST,
    )
    info = call(server_module, "get_image_info", repository=REPO, tag=TAG).data
    assert info["digest"] == MANIFEST_DIGEST  # computed, not the bogus header


def test_repository_names_use_the_distribution_grammar(server_module, registry):
    # `__` and repeated `-` are valid separators; the 404 (not the validation
    # message) shows the name passed validation. The registry host lives in
    # OCI_REGISTRY_URL and is not part of the repository name.
    for name in ("org/team__name", "org/a--b"):
        registry.routes[f"/v2/{name}/tags/list"] = (
            200, {}, json.dumps({"name": name, "tags": []}).encode(),
        )
        assert call(server_module, "list_image_tags", repository=name).data == []
    with pytest.raises(ToolError, match="OCI repository name"):
        call(server_module, "list_image_tags", repository="ORG/Name")
