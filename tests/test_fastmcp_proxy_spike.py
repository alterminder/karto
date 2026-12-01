import asyncio
from types import SimpleNamespace

from fastmcp import Client

import karto.proxy as proxy_module
from karto.proxy import (
    CallRecorder,
    build_proxy,
    split_exposed_name,
    stub_config,
)


def test_split_exposed_name_uses_known_servers():
    servers = ["github", "kubernetes", "k8s_extra"]
    assert split_exposed_name("github_get_pull_request", servers) == (
        "github",
        "get_pull_request",
    )
    assert split_exposed_name("kubernetes_pods_list", servers) == (
        "kubernetes",
        "pods_list",
    )
    assert split_exposed_name("k8s_extra_resources_get", servers) == (
        "k8s_extra",
        "resources_get",
    )


def test_middleware_sees_proxied_calls_and_stable_client_session():
    async def scenario():
        recorder = CallRecorder(stub_config()["mcpServers"].keys())
        proxy = build_proxy(recorder=recorder)

        async with Client(proxy, mode="legacy") as client:
            tools = sorted(tool.name for tool in await client.list_tools())
            await client.call_tool("github_get_pull_request", {"number": 42})
            await client.call_tool("kubernetes_pods_list", {"namespace": "default"})
            first_session = recorder.calls[-1].session_id

        async with Client(proxy, mode="legacy") as client:
            await client.call_tool("github_get_pull_request", {"number": 43})
            second_session = recorder.calls[-1].session_id

        return recorder, tools, first_session, second_session

    recorder, tools, first_session, second_session = asyncio.run(scenario())

    assert tools == ["github_get_pull_request", "kubernetes_pods_list"]

    first_calls = recorder.calls_for(first_session)
    assert len(first_calls) == 2
    github_call, kubernetes_call = first_calls
    assert github_call.exposed_name == "github_get_pull_request"
    assert github_call.server == "github"
    assert github_call.tool == "get_pull_request"
    assert github_call.arguments == {"number": 42}
    assert github_call.result["merge_commit_sha"] == "a1b2c3d"
    assert github_call.called_at is not None

    assert kubernetes_call.server == "kubernetes"
    assert kubernetes_call.tool == "pods_list"
    assert kubernetes_call.arguments == {"namespace": "default"}
    assert kubernetes_call.result["items"][0]["metadata"]["name"] == "checkout-7f9c"

    assert first_session and first_session != second_session
    assert recorder.session_ids() == {first_session, second_session}
    assert len({call.call_id for call in recorder.calls}) == 3


def test_local_proxy_tools_are_not_recorded():
    async def scenario():
        recorder = CallRecorder(stub_config()["mcpServers"].keys())
        proxy = build_proxy(recorder=recorder)

        @proxy.tool
        def graph_path(start: str) -> dict:
            return {"found": False, "start": start}

        async with Client(proxy, mode="legacy") as client:
            local = await client.call_tool("graph_path", {"start": "pr-42"})
            upstream = await client.call_tool(
                "github_get_pull_request", {"number": 42}
            )

        return recorder, local, upstream

    recorder, local, upstream = asyncio.run(scenario())

    # The local result comes back intact and the upstream call is still recorded.
    assert local.structured_content == {"found": False, "start": "pr-42"}
    assert upstream.structured_content["merge_commit_sha"] == "a1b2c3d"
    assert [call.exposed_name for call in recorder.calls] == [
        "github_get_pull_request"
    ]


def test_capture_failure_never_blocks_or_alters_the_result(monkeypatch):
    recorder = CallRecorder(["github"])
    recorder.router.register("github", ["get_pull_request"], "github")
    context = SimpleNamespace(
        message=SimpleNamespace(
            name="github_get_pull_request", arguments={"number": 42}
        ),
        fastmcp_context=None,
    )
    sentinel = object()

    async def call_next(_context):
        return sentinel

    def broken_capture(_result):
        raise RuntimeError("capture broke")

    monkeypatch.setattr(proxy_module, "_extract_result", broken_capture)

    returned = asyncio.run(recorder.on_call_tool(context, call_next))

    assert returned is sentinel
    assert recorder.calls == []
