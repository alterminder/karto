"""The Kubernetes replay stub refuses Secret reads like kubernetes-mcp-server
v0.1.3 with the recommended config (read_only, denied_resources Secret).

The refusal shape comes from the upstream source: one isError text block whose
message matches `failed to get resource:(.+:)? resource not allowed: /v1,
Kind=Secret` (and `failed to list resources: ...` for lists) — the exact
regexes of the upstream's own tests (pkg/mcp/resources_test.go:193, 486).
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from karto.config import build_runtime
from karto.stubs.fixtures import register_kubernetes
from test_graph_path import ROOT

GET_DENIED = re.compile(
    r"failed to get resource:( .+:)? resource not allowed: /v1, Kind=Secret"
)
LIST_DENIED = re.compile(
    r"failed to list resources:( .+:)? resource not allowed: /v1, Kind=Secret"
)
NOT_FOUND = re.compile(r'^failed to get resource: \S+ "[^"]*" not found$')
# What the Secret fixture carries; no non-refusal answer may contain any of it.
FIXTURE_MARKERS = ("kind: Secret", "ghp_1234567890", "Z2hwXzEyMzQ1Njc4")

# The regression cases: an unmatched request used to serve the whole
# checkout-git Secret fixture, token included.
UNMATCHED = {
    "configmap": {"apiVersion": "v1", "kind": "ConfigMap", "name": "c", "namespace": "shop"},
    "wrong_kind": {"apiVersion": "v1", "kind": "Widget", "name": "w", "namespace": "shop"},
    "misspelled_name": {"apiVersion": "v1", "kind": "Secret", "name": "checkout-gi", "namespace": "shop"},
    "misspelled_name_other_kind": {"apiVersion": "v1", "kind": "ConfigMap", "name": "checkout-gi", "namespace": "shop"},
    "lowercase_kind": {"apiVersion": "v1", "kind": "secret", "name": "checkout-git", "namespace": "shop"},
}


def _call(tool: str, args: dict):
    mcp = FastMCP("kubernetes-fixtures")
    register_kubernetes(mcp)

    async def call():
        async with Client(mcp) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(call())


def _refusal(result, pattern):
    assert result.is_error is True
    assert result.structured_content is None
    [block] = result.content
    assert re.search(pattern, block.text), block.text
    return block.text


def test_secret_get_is_refused_with_the_real_shape():
    text = _refusal(
        _call(
            "resources_get",
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "name": "checkout-git",
                "namespace": "shop",
            },
        ),
        GET_DENIED,
    )
    assert "/api/v1/namespaces/shop/secrets/checkout-git" in text


def test_secret_list_is_refused_namespaced_and_all_namespaces():
    for args, path in (
        ({"apiVersion": "v1", "kind": "Secret", "namespace": "shop"},
         "/api/v1/namespaces/shop/secrets"),
        ({"apiVersion": "v1", "kind": "Secret"},
         "/api/v1/secrets"),
    ):
        text = _refusal(_call("resources_list", args), LIST_DENIED)
        assert path in text


def test_unknown_name_or_kind_returns_the_real_not_found_shape():
    for label, args in UNMATCHED.items():
        result = _call("resources_get", args)
        assert result.is_error is True, label
        [block] = result.content
        if args["kind"] == "Secret":
            # Refusal depends on the requested kind, not the name: even a
            # misspelled name is refused (shape asserted in the first test).
            assert re.search(GET_DENIED, block.text), (label, block.text)
            continue
        assert result.structured_content == {"code": 404, "reason": "NotFound"}, label
        assert re.match(NOT_FOUND, block.text), (label, block.text)
    pod = _call("pods_get", {"name": "checkout-7f9c", "namespace": "shop"})
    assert pod.is_error is False


def test_no_unmatched_request_returns_the_secret_fixture_or_its_token():
    for label, args in UNMATCHED.items():
        result = _call("resources_get", args)
        [block] = result.content
        for marker in FIXTURE_MARKERS:
            assert marker not in block.text, (label, block.text)


def test_no_code_path_serves_the_secret_fixture():
    from karto.stubs import fixtures as stub

    source = Path(stub.__file__).read_text(encoding="utf-8")
    assert "secret_get" not in source


def test_the_agent_sees_the_refusal_through_the_proxy(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def error_text(client, args):
        try:
            await client.call_tool("kubernetes_resources_get", args)
        except ToolError as error:
            return str(error)
        return None

    async def scenario():
        async with Client(runtime.proxy) as client:
            refusal = await error_text(
                client,
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "name": "checkout-git",
                    "namespace": "shop",
                },
            )
            # The review blocker: a non-Secret request used to reach the agent
            # with the full Secret fixture, token included.
            config_map = await error_text(
                client, UNMATCHED["configmap"]
            )
            return refusal, config_map

    try:
        refusal, config_map = asyncio.run(scenario())
    finally:
        runtime.close()
    assert refusal is not None, "a Secret get must come back as an error"
    assert re.search(GET_DENIED, refusal), refusal
    assert config_map is not None, "an unmatched get must come back as an error"
    assert re.match(NOT_FOUND, config_map), config_map
    for marker in FIXTURE_MARKERS:
        assert marker not in config_map, config_map
