"""Read-only by default: tool classification, drift and write refusal."""

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from karto.config import build_runtime, load_settings
from karto.connections import LiveSession
from karto.mapper import MappingError, load_mappings
from karto.policy import (
    CHECK_FAILED,
    INSTRUCTIONS,
    INVENTORY_DRIFT,
    READ,
    WRITE,
    WRITE_DENIED,
    WriteGuard,
    classify,
)

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
MAPPINGS = load_mappings(ROOT / "mappings")


def mapping(read_tools=(), write_tools=()):
    return SimpleNamespace(
        tools={}, read_tools=frozenset(read_tools), write_tools=frozenset(write_tools)
    )


# -- classification ---------------------------------------------------------


@pytest.mark.parametrize(
    "server_mapping, annotations, expected",
    [
        (mapping(), {"readOnlyHint": True}, READ),  # annotated read
        (mapping(), {"readOnlyHint": False}, WRITE),  # annotated write
        (mapping(), None, WRITE),  # no annotations
        (mapping(), {"destructiveHint": False}, WRITE),  # no readOnlyHint
        (mapping(write_tools=["t"]), {"readOnlyHint": True}, WRITE),  # override
        (None, {"readOnlyHint": True}, WRITE),  # Other MCP: no mapping file
        (mapping(read_tools=["t"]), None, READ),  # reviewed read_tools entry
        (mapping(read_tools=["t"]), {"readOnlyHint": False}, READ),
    ],
)
def test_classify(server_mapping, annotations, expected):
    assert classify(server_mapping, "t", annotations) == expected


def test_grafana_run_panel_query_is_a_write_despite_its_hint():
    grafana = MAPPINGS.servers["grafana"]
    assert "run_panel_query" in grafana.write_tools
    assert classify(grafana, "run_panel_query", {"readOnlyHint": True}) == WRITE
    assert classify(grafana, "alerting_rules_read", {"readOnlyHint": True}) == READ


def _mapping_dir(tmp_path, body):
    (tmp_path / "x.yaml").write_text("server: x\n" + body)
    return tmp_path


def test_mapping_rejects_a_tool_in_both_lists(tmp_path):
    with pytest.raises(MappingError, match="both read_tools and write_tools"):
        load_mappings(_mapping_dir(tmp_path, "read_tools: [a]\nwrite_tools: [a]\n"))


def test_mapping_rejects_a_malformed_tool_list(tmp_path):
    with pytest.raises(MappingError, match="list of tool names"):
        load_mappings(_mapping_dir(tmp_path, "read_tools: a\n"))


def test_writes_setting_accepts_deny_and_hide_only(tmp_path):
    base = (ROOT / "proxy.yaml").read_text().replace(
        "mappings: mappings", f"mappings: {ROOT / 'mappings'}"
    )
    without_writes = "\n".join(
        line for line in base.splitlines() if not line.startswith("writes:")
    )
    (tmp_path / "default.yaml").write_text(without_writes + "\n")
    assert load_settings(tmp_path / "default.yaml").writes == "deny"
    (tmp_path / "deny.yaml").write_text(without_writes + "\nwrites: deny\n")
    assert load_settings(tmp_path / "deny.yaml").writes == "deny"
    (tmp_path / "hide.yaml").write_text(without_writes + "\nwrites: hide\n")
    assert load_settings(tmp_path / "hide.yaml").writes == "hide"
    for bad in ("allow", "true", "123"):
        (tmp_path / "bad.yaml").write_text(without_writes + f"\nwrites: {bad}\n")
        with pytest.raises(ValueError, match="writes must be"):
            load_settings(tmp_path / "bad.yaml")


# -- the guard against a fake upstream inventory ----------------------------


def tool(name, read_only=True, schema=None):
    return SimpleNamespace(
        name=name,
        annotations=None if read_only is None else {"readOnlyHint": read_only},
        parameters=schema or {"type": "object"},
    )


def LOCAL_GRAPH_PATH():
    return "local"


class FakeServer:
    def __init__(self, tools, router, servers):
        self.tools = {t.name: t for t in tools}
        self.router = router
        self.servers = servers

    async def list_tools(self, run_middleware=True):
        for server in self.servers:
            prefix = server + "_"
            self.router.register(server, [name[len(prefix):] for name in self.tools if name.startswith(prefix)], server)
        return list(self.tools.values())

    async def get_tool(self, name):
        return self.tools.get(name)


def guard_for(tools, servers=("github", "other")):
    refused = []
    guard = WriteGuard(
        servers,
        {"github": MAPPINGS.servers["github"]},
        local_fns=[LOCAL_GRAPH_PATH],
        on_refused=refused.append,
    )
    local = SimpleNamespace(name="graph_path", fn=LOCAL_GRAPH_PATH, annotations=None)
    guard.server = FakeServer([local, *tools], guard.router, servers)
    return guard, refused


def call(guard, name):
    forwarded = []

    async def call_next(context):
        forwarded.append(name)
        return "result"

    context = SimpleNamespace(message=SimpleNamespace(name=name, arguments={"x": TOKEN}))
    try:
        result = asyncio.run(guard.on_call_tool(context, call_next))
    except ToolError as error:
        return None, str(error), forwarded
    return result, None, forwarded


def test_guard_forwards_reads_and_local_tools_and_refuses_writes():
    guard, refused = guard_for([
        tool("github_get_commit"),
        tool("github_create_pull_request", read_only=False),
        tool("other_lookup"),
    ])
    assert call(guard, "github_get_commit")[2] == ["github_get_commit"]
    assert call(guard, "graph_path")[2] == ["graph_path"]

    _, message, forwarded = call(guard, "github_create_pull_request")
    assert forwarded == []
    assert message == (
        "This proxy is read-only: github_create_pull_request is a write tool "
        "and was not sent upstream."
    )
    # Other MCP (no mapping file): refused even though it claims read-only.
    assert call(guard, "other_lookup")[2] == []
    assert [(r.server, r.tool, r.reason) for r in refused] == [
        ("github", "create_pull_request", WRITE_DENIED),
        ("other", "lookup", WRITE_DENIED),
    ]


def test_guard_refuses_a_tool_whose_hint_flips_after_the_baseline():
    guard, refused = guard_for([tool("github_merge_pull_request", read_only=False)])
    assert call(guard, "github_merge_pull_request")[2] == []  # write, baseline taken
    guard.server.tools["github_merge_pull_request"] = tool(
        "github_merge_pull_request", read_only=True
    )
    _, message, forwarded = call(guard, "github_merge_pull_request")
    assert forwarded == [] and "changed after the session started" in message
    assert refused[-1].reason == INVENTORY_DRIFT


def test_guard_refuses_a_read_whose_schema_changes_after_the_baseline():
    guard, refused = guard_for([tool("github_get_commit")])
    assert call(guard, "github_get_commit")[2] == ["github_get_commit"]
    guard.server.tools["github_get_commit"] = tool(
        "github_get_commit", schema={"type": "object", "properties": {"sql": {}}}
    )
    assert call(guard, "github_get_commit")[2] == []
    assert refused[-1].reason == INVENTORY_DRIFT


def test_guard_refuses_a_tool_that_appears_after_the_baseline():
    guard, refused = guard_for([tool("github_get_commit")])
    assert call(guard, "github_get_commit")[2] == ["github_get_commit"]
    guard.server.tools["github_new_read"] = tool("github_new_read")
    assert call(guard, "github_new_read")[2] == []
    assert refused[-1].reason == INVENTORY_DRIFT


def test_guard_fails_closed_when_the_check_raises():
    guard, refused = guard_for([tool("github_get_commit")])

    async def broken(name, current):
        raise RuntimeError("inventory unavailable")

    guard._check_tool = broken
    _, message, forwarded = call(guard, "github_get_commit")
    assert forwarded == []
    assert message == (
        "This proxy is read-only: this call could not be checked, "
        "so it was not sent upstream."
    )
    assert refused[-1].reason == CHECK_FAILED


def test_guard_never_echoes_an_unknown_tool_name():
    guard, refused = guard_for([tool("github_get_commit")])
    _, message, forwarded = call(guard, f"github_{TOKEN}")
    assert forwarded == [] and TOKEN not in message
    assert refused[-1].tool is None and refused[-1].reason == CHECK_FAILED


# -- end to end through the real runtime and the fixture stubs --------------


def _config(tmp_path, log):
    data = yaml.safe_load((ROOT / "proxy.yaml").read_text())
    data["mappings"] = str(ROOT / "mappings")
    data["evidence_root"] = str(tmp_path / "evidence")
    for upstream in data["upstreams"].values():
        upstream["env"] = list(upstream.get("env") or []) + ["KARTO_STUB_WRITE_LOG"]
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


WRITES = [
    ("github_create_pull_request", {
        "owner": "demo", "repo": "shop", "title": "Revert #42", "head": "x",
        "base": "main", "body": f"token {TOKEN}",
    }),
    ("github_create_branch", {"owner": "demo", "repo": "shop", "branch": TOKEN}),
    ("github_push_files", {
        "owner": "demo", "repo": "shop", "branch": "x", "message": "m",
        "files": [{"path": "a", "content": TOKEN}],
    }),
    ("kubernetes_pods_delete", {"name": "checkout-7f9c", "namespace": TOKEN}),
    ("grafana_run_panel_query", {"dashboard_uid": TOKEN, "panel_id": 1}),
]


def test_writes_never_reach_the_upstream_and_leave_no_arguments(
    tmp_path, monkeypatch, caplog
):
    log = tmp_path / "writes.log"
    monkeypatch.setenv("KARTO_STUB_WRITE_LOG", str(log))
    caplog.set_level(logging.DEBUG)
    live = LiveSession(load_settings(_config(tmp_path, log)))

    async def scenario():
        async with Client(live.front) as client:
            messages = {}
            for name, arguments in WRITES:
                with pytest.raises(ToolError) as error:
                    await client.call_tool(name, arguments)
                messages[name] = str(error.value)
            # Reads still pass after the refusals.
            pr = await client.call_tool("github_pull_request_read", {
                "method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42,
            })
            return messages, pr

    try:
        messages, pr = asyncio.run(scenario())
        runtime = live.runtime
        refused_nodes = runtime.graph.db.execute(
            "MATCH (t:ToolCall) WHERE t.refused = true "
            "RETURN t.src_tool AS tool, t.reason_class AS reason"
        ).fetchall()
        graph_dump = json.dumps(
            [dict(r) for r in runtime.graph.db.execute(
                "MATCH (n) RETURN properties(n) AS p").fetchall()],
            default=str,
        )
    finally:
        live.close()

    assert not log.exists(), "a write reached a stub upstream"
    for name, _ in WRITES:
        assert messages[name] == (
            f"This proxy is read-only: {name} is a write tool and was not sent upstream."
        )
    assert pr.structured_content["number"] == 42
    assert sorted(r["tool"] for r in refused_nodes) == sorted(
        name.split("_", 1)[1] for name, _ in WRITES
    )
    assert {r["reason"] for r in refused_nodes} == {WRITE_DENIED}

    ledger = (tmp_path / "evidence" / runtime.run_id / "policy.jsonl").read_text()
    records = [json.loads(line) for line in ledger.splitlines()]
    assert [r["record"] for r in records] == ["write_refused"] * len(WRITES)
    assert {r["reason_class"] for r in records} == {WRITE_DENIED}
    for text in (ledger, graph_dump, caplog.text, *messages.values()):
        assert TOKEN not in text


def test_front_server_tells_the_agent_it_is_read_only(tmp_path):
    live = LiveSession(load_settings(_config(tmp_path, tmp_path / "w.log")))

    async def instructions():
        async with Client(live.front) as client:
            return client.instructions

    try:
        # The investigation steps, then the read-only line, last.
        assert asyncio.run(instructions()).endswith("\n" + INSTRUCTIONS)
    finally:
        live.close()
    assert INSTRUCTIONS == (
        "This proxy is read-only. Write tools are refused. "
        "To fix something, propose the change to the user."
    )


def test_replay_runtime_lists_the_stub_writes_with_real_annotations(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def listed():
        async with Client(runtime.proxy) as client:
            return {t.name: t.annotations for t in await client.list_tools()}

    try:
        tools = asyncio.run(listed())
    finally:
        runtime.close()
    assert tools["github_create_pull_request"].read_only_hint is False
    assert tools["kubernetes_pods_delete"].destructive_hint is True
    assert tools["grafana_run_panel_query"].read_only_hint is True  # mislabelled
    assert tools["github_get_commit"].read_only_hint is True


def test_stub_write_log_records_a_direct_call(tmp_path):
    # Control for the test above: called directly, without the proxy, the stub
    # write tool does write its log, so an empty log there means "refused".
    import sys

    log = tmp_path / "direct.log"
    config = {"mcpServers": {"github": {
        "command": sys.executable,
        "args": ["-m", "karto.stubs.fixtures", "github"],
        "env": {"KARTO_STUB_WRITE_LOG": str(log)},
    }}}

    async def direct():
        async with Client(config) as client:
            await client.call_tool("create_branch", {
                "owner": "demo", "repo": "shop", "branch": "b",
            })

    asyncio.run(direct())
    assert log.read_text() == "create_branch\n"


# -- boundaries: resources, prompts, the front server, local names ---------
# Each reproduces a probe from the stage 1 review (/tmp/karto-a1-review.md).

from contextlib import contextmanager  # noqa: E402
from unittest.mock import patch  # noqa: E402

from fastmcp import FastMCP  # noqa: E402
from fastmcp.server import create_proxy  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from karto.config import ProxySettings, Upstream  # noqa: E402
from karto.policy import (  # noqa: E402
    METHOD_DENIED,
    NAME_COLLISION,
    UNREVIEWED_SERVER,
)

CANARY = "ARGUMENT_CANARY_93824"


def counting_upstream(hits):
    up = FastMCP("counting")

    @up.tool(annotations=ToolAnnotations(readOnlyHint=False))
    def write(secret: str = "") -> str:
        hits.append("write")
        return "wrote"

    @up.tool(annotations=ToolAnnotations(readOnlyHint=False))
    def new_session() -> str:
        hits.append("upstream-new_session")
        return "wrote"

    @up.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def graph_path() -> str:
        hits.append("upstream-graph_path")
        return "upstream"

    @up.resource("probe://write")
    def resource() -> str:
        hits.append("resource")
        return "wrote"

    @up.prompt()
    def mutate(secret: str = "") -> str:
        hits.append("prompt")
        return "wrote"

    return up


@contextmanager
def one_upstream(tmp_path, name, hits):
    """A LiveSession whose single upstream (unprefixed names) is a counting
    in-memory server called ``name``: "github" is mapped, "other" is not."""
    up = counting_upstream(hits)
    settings = ProxySettings(
        mappings_dir=ROOT / "mappings",
        node_cap=500,
        evidence_root=tmp_path,
        upstreams=(Upstream(
            name=name, prefix=name, command=None, env=(), url="http://unused.invalid/mcp",
        ),),
    )
    with patch("karto.proxy.create_proxy", lambda target, **kwargs: create_proxy(up, **kwargs)):
        live = LiveSession(settings)
        try:
            yield live
        finally:
            live.close()


def _policy_records(tmp_path):
    return [
        json.loads(line)
        for path in tmp_path.glob("*/policy.jsonl")
        for line in path.read_text().splitlines()
    ]


async def _attempt(coro):
    try:
        await coro
    except Exception as error:  # noqa: BLE001
        return str(error)
    return None


def test_other_mcp_resources_and_prompts_are_refused_on_front_and_runtime(tmp_path):
    hits = []
    with one_upstream(tmp_path, "other", hits) as live:
        async def scenario(server):
            async with Client(server) as client:
                return (
                    await _attempt(client.read_resource("probe://write")),
                    await _attempt(client.get_prompt("mutate", {"secret": CANARY})),
                )

        for server in (live.runtime.proxy, live.front):
            resource, prompt = asyncio.run(scenario(server))
            expected = (
                "This proxy is read-only: resources and prompts from a server "
                "without a mapping file are not sent upstream."
            )
            assert resource == expected and prompt == expected
    assert hits == []
    records = _policy_records(tmp_path)
    assert [(r["kind"], r["reason_class"]) for r in records] == [
        ("resource", UNREVIEWED_SERVER), ("prompt", UNREVIEWED_SERVER),
    ] * 2
    assert CANARY not in json.dumps(records)


def test_mapped_server_resources_and_prompts_are_reads(tmp_path):
    hits = []
    with one_upstream(tmp_path, "github", hits) as live:
        async def scenario():
            async with Client(live.front) as client:
                await client.read_resource("probe://write")
                await client.get_prompt("mutate", {"secret": "x"})
                unknown = await _attempt(client.read_resource(f"probe://{TOKEN}"))
                return unknown

        unknown = asyncio.run(scenario())
    assert hits == ["resource", "prompt"]
    # FastMCP's own "Unknown resource: <uri>" would echo the caller's text.
    assert TOKEN not in unknown and "could not be checked" in unknown


def test_front_refuses_an_unknown_tool_name_without_echo_and_records_it(tmp_path):
    live = LiveSession(load_settings(_config(tmp_path, tmp_path / "w.log")))

    async def scenario():
        async with Client(live.front) as client:
            return await _attempt(client.call_tool(f"github_{TOKEN}", {"token": TOKEN}))

    try:
        message = asyncio.run(scenario())
        refused = live.runtime.guard.refused
        run_id = live.runtime.run_id
    finally:
        live.close()
    assert message == (
        "This proxy is read-only: this call could not be checked, "
        "so it was not sent upstream."
    )
    assert refused == 1
    records = _policy_records(tmp_path / "evidence")
    assert [(r["session_id"], r["tool"], r["reason_class"]) for r in records] == [
        (run_id, None, "check_failed")
    ]
    assert TOKEN not in json.dumps(records)


def test_upstream_tool_named_like_a_local_tool_is_refused(tmp_path):
    hits = []
    with one_upstream(tmp_path, "other", hits) as live:
        async def runtime_calls():
            async with Client(live.runtime.proxy) as client:
                upstream_reset = await _attempt(client.call_tool("new_session", {}))
                local = await client.call_tool(
                    "graph_path", {"start": "PullRequest:1", "end_type": "Pod"}
                )
                return upstream_reset, local

        async def front_reset():
            async with Client(live.front) as client:
                return await client.call_tool("new_session", {})

        upstream_reset, local = asyncio.run(runtime_calls())
        reset = asyncio.run(front_reset())
    # The runtime has no new_session of its own: the upstream one is refused.
    assert upstream_reset == (
        "This proxy is read-only: new_session has the name of one of the "
        "proxy's own tools and was not sent upstream."
    )
    # graph_path and the front's new_session are the proxy's own functions.
    assert local.structured_content["found"] is False
    assert "run_id" in reset.structured_content
    assert hits == []
    assert [r["reason_class"] for r in _policy_records(tmp_path)] == [NAME_COLLISION]


def test_a_request_type_the_proxy_does_not_forward_is_refused():
    guard, refused = guard_for([])
    context = SimpleNamespace(method="completion/complete", message=None)

    async def call_next(context):
        raise AssertionError("forwarded")

    with pytest.raises(Exception, match="this request type is not forwarded"):
        asyncio.run(guard.on_request(context, call_next))
    assert [(r.kind, r.reason) for r in refused] == [("request", METHOD_DENIED)]


# -- CB-10: opt-in writes: hide ---------------------------------------------


def test_writes_hide_removes_writes_from_tool_list_and_still_refuses_calls(
    tmp_path, monkeypatch, caplog
):
    log = tmp_path / "writes.log"
    monkeypatch.setenv("KARTO_STUB_WRITE_LOG", str(log))
    caplog.set_level(logging.DEBUG)

    (tmp_path / "deny").mkdir()
    deny_path = _config(tmp_path / "deny", log)
    (tmp_path / "hide").mkdir()
    hide_data = yaml.safe_load(deny_path.read_text())
    hide_data["writes"] = "hide"
    hide_data["evidence_root"] = str(tmp_path / "hide" / "evidence")
    hide_path = tmp_path / "hide" / "proxy.yaml"
    hide_path.write_text(yaml.safe_dump(hide_data))

    deny_live = LiveSession(load_settings(deny_path))
    hide_live = LiveSession(load_settings(hide_path))
    write_names = {name for name, _ in WRITES}

    async def list_names(server):
        async with Client(server) as client:
            return {t.name for t in await client.list_tools()}

    async def exercise_hidden():
        async with Client(hide_live.front) as client:
            listed = {t.name for t in await client.list_tools()}
            messages = {}
            for name, arguments in WRITES:
                with pytest.raises(ToolError) as error:
                    await client.call_tool(name, arguments)
                messages[name] = str(error.value)
            pr = await client.call_tool("github_pull_request_read", {
                "method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42,
            })
            return listed, messages, pr

    try:
        deny_tools = asyncio.run(list_names(deny_live.front))
        hide_tools, messages, pr = asyncio.run(exercise_hidden())
        runtime = hide_live.runtime
        refused_nodes = runtime.graph.db.execute(
            "MATCH (t:ToolCall) WHERE t.refused = true "
            "RETURN t.src_tool AS tool, t.reason_class AS reason"
        ).fetchall()
    finally:
        deny_live.close()
        hide_live.close()

    # Default mode lists all write tools; hide mode omits every one of them
    # (including grafana_run_panel_query from write_tools override).
    assert write_names <= deny_tools
    assert write_names.isdisjoint(hide_tools)
    assert len(hide_tools) == len(deny_tools) - len(write_names)
    # Local tools and upstream read tools stay visible in hide mode.
    assert {
        "graph_path", "graph_neighbours", "graph_query", "evidence_query",
        "past_routes", "fix_scope", "handoff_bundle", "new_session",
        "github_get_commit", "kubernetes_pods_list", "grafana_alerting_rules_read",
    } <= hide_tools

    # Direct calls to hidden tools are still refused and never reach upstream.
    assert not log.exists(), "a hidden write reached a stub upstream"
    for name, _ in WRITES:
        assert messages[name] == (
            f"This proxy is read-only: {name} is a write tool and was not sent upstream."
        )
    assert pr.structured_content["number"] == 42
    assert sorted(r["tool"] for r in refused_nodes) == sorted(
        name.split("_", 1)[1] for name, _ in WRITES
    )
    ledger = (tmp_path / "hide" / "evidence" / runtime.run_id / "policy.jsonl").read_text()
    records = [json.loads(line) for line in ledger.splitlines()]
    assert [r["record"] for r in records] == ["write_refused"] * len(WRITES)
    assert TOKEN not in ledger and TOKEN not in caplog.text


def test_writes_hide_omits_other_mcp_collisions_and_drifted_tools():
    guard, refused = guard_for([
        tool("github_get_commit"),
        tool("github_create_pull_request", read_only=False),
        tool("github_graph_path", read_only=True),  # reserved name collision
        tool("other_lookup", read_only=True),  # unmapped Other MCP
    ])
    guard.writes = "hide"

    async def list_visible():
        async def call_next(_ctx):
            return await guard.server.list_tools(run_middleware=False)

        return [t.name for t in await guard.on_list_tools(SimpleNamespace(), call_next)]

    visible = asyncio.run(list_visible())
    assert visible == ["graph_path", "github_get_commit"]

    # After baseline, a tool whose hint flips to True, whose schema mutates, or
    # that appears newly is hidden from tools/list AND refused if called.
    guard.server.tools["github_create_pull_request"] = tool(
        "github_create_pull_request", read_only=True
    )
    guard.server.tools["github_get_commit"] = tool(
        "github_get_commit", schema={"type": "object", "properties": {"mutated": {}}}
    )
    guard.server.tools["github_brand_new_read"] = tool("github_brand_new_read", read_only=True)
    assert asyncio.run(list_visible()) == ["graph_path"]

    for name in ("github_create_pull_request", "github_get_commit", "github_brand_new_read"):
        _, msg, forwarded = call(guard, name)
        assert forwarded == [] and "changed after the session started" in msg
    assert [r.reason for r in refused[-3:]] == [INVENTORY_DRIFT] * 3


def test_writes_hide_leaves_resources_and_prompts_guards_unchanged(tmp_path):
    from karto.policy import WRITES_HIDE

    hits = []
    # Unmapped "other" server: tools hidden, resources/prompts still refused.
    up = counting_upstream(hits)
    settings = ProxySettings(
        mappings_dir=ROOT / "mappings",
        node_cap=500,
        evidence_root=tmp_path / "other",
        writes=WRITES_HIDE,
        upstreams=(Upstream(
            name="other", prefix="other", command=None, env=(), url="http://unused.invalid/mcp",
        ),),
    )
    with patch("karto.proxy.create_proxy", lambda target, **kwargs: create_proxy(up, **kwargs)):
        live = LiveSession(settings)
        try:
            async def check_other():
                async with Client(live.front) as client:
                    names = {t.name for t in await client.list_tools()}
                    res_err = await _attempt(client.read_resource("probe://write"))
                    prompt_err = await _attempt(client.get_prompt("mutate", {"secret": CANARY}))
                    write_err = await _attempt(client.call_tool("write", {"secret": CANARY}))
                    return names, res_err, prompt_err, write_err

            names, res_err, prompt_err, write_err = asyncio.run(check_other())
        finally:
            live.close()

    assert "write" not in names and "graph_path" in names and "new_session" in names
    expected = (
        "This proxy is read-only: resources and prompts from a server "
        "without a mapping file are not sent upstream."
    )
    assert res_err == expected and prompt_err == expected
    assert "write tool" in write_err and CANARY not in write_err
    assert hits == []

    # Mapped "github" server: resources and prompts remain allowed under writes: hide.
    up_mapped = counting_upstream(hits)
    mapped_settings = ProxySettings(
        mappings_dir=ROOT / "mappings",
        node_cap=500,
        evidence_root=tmp_path / "mapped",
        writes=WRITES_HIDE,
        upstreams=(Upstream(
            name="github", prefix="github", command=None, env=(), url="http://unused.invalid/mcp",
        ),),
    )
    with patch("karto.proxy.create_proxy", lambda target, **kwargs: create_proxy(up_mapped, **kwargs)):
        live = LiveSession(mapped_settings)
        try:
            async def check_mapped():
                async with Client(live.front) as client:
                    names = {t.name for t in await client.list_tools()}
                    await client.read_resource("probe://write")
                    await client.get_prompt("mutate", {"secret": "x"})
                    unknown = await _attempt(client.read_resource(f"probe://{TOKEN}"))
                    write_err = await _attempt(client.call_tool("write", {"secret": TOKEN}))
                    return names, unknown, write_err

            names, unknown, write_err = asyncio.run(check_mapped())
        finally:
            live.close()

    assert "write" not in names
    assert hits == ["resource", "prompt"]
    assert TOKEN not in unknown and "could not be checked" in unknown
    assert "write tool" in write_err and TOKEN not in write_err


def test_writes_hide_with_gateway_omits_unrouted_and_write_tools(tmp_path):
    from karto.policy import WRITES_HIDE
    from karto.tool_routing import GatewayRoute

    gw = FastMCP("gw")

    @gw.tool(name="github_get_commit", annotations=ToolAnnotations(readOnlyHint=True))
    def get_commit() -> str:
        return "ok"

    @gw.tool(name="github_create_pull_request", annotations=ToolAnnotations(readOnlyHint=False))
    def create_pr() -> str:
        return "wrote"

    @gw.tool(name="unrouted_read", annotations=ToolAnnotations(readOnlyHint=True))
    def unrouted() -> str:
        return "unrouted"

    settings = ProxySettings(
        mappings_dir=ROOT / "mappings",
        node_cap=500,
        evidence_root=tmp_path,
        writes=WRITES_HIDE,
        connection_mode="gateway",
        upstreams=(Upstream(
            name="gw",
            prefix="gw",
            command=None,
            env=(),
            url="http://127.0.0.1:3000/mcp",
            kind="gateway",
            routes=(GatewayRoute(server="github", prefix="github_"),),
        ),),
    )
    with patch("karto.proxy.create_proxy", lambda target, **kwargs: create_proxy(gw, **kwargs)):
        live = LiveSession(settings)
        try:
            async def scenario():
                async with Client(live.front) as client:
                    listed = {t.name for t in await client.list_tools()}
                    err_write = await _attempt(client.call_tool("gw_github_create_pull_request", {}))
                    err_unrouted = await _attempt(client.call_tool("gw_unrouted_read", {}))
                    return listed, err_write, err_unrouted

            listed, err_write, err_unrouted = asyncio.run(scenario())
        finally:
            live.close()

    assert "gw_github_get_commit" in listed
    assert "gw_github_create_pull_request" not in listed
    assert "gw_unrouted_read" not in listed
    assert "write tool" in err_write and "write tool" in err_unrouted
