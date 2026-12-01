from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import stat
import sys
from datetime import UTC, datetime

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from karto.config import Upstream
from karto.mapper import load_mappings
from karto.policy import WriteGuard
from karto.proxy import ToolCallRecord
from karto.redact import register_secret
from test_connections import ROOT, _call, _live, _on_loop, _tile, _upstream

DRAFT = '''server: solo
read_tools: [get_commit]
tools:
  get_commit:
    node: Pod
    key: sha
    props:
      name: sha
    edges:
      - type: RUNS_IMAGE
        to: ImageTag
        key: sha
        props:
          tag: sha
joins:
  - from: ImageTag.tag
    to: Commit.sha
'''


def mappings(tmp_path):
    directory = tmp_path / "mappings"
    shutil.copytree(ROOT / "mappings", directory)
    (directory / "solo.yaml").write_text(
        "# person reviewed reads\nserver: solo\nread_tools: [get_commit]\ntools: {}\n"
    )
    return directory


@pytest.mark.parametrize("yaml_text, message", [
    ("server: [", "node"),
    (DRAFT.replace("get_commit:\n", "unknown_tool:\n"), "reviewed read"),
    (DRAFT.replace("get_commit:\n", "create_commit:\n"), "reviewed read"),
    (DRAFT.replace("node: Pod", "node: Secret"), "node"),
    (DRAFT.replace("node: Pod", "node: secret"), "node"),
    (DRAFT.replace("to: Commit.sha", "to: Commit.not_a_key"), "join"),
    (DRAFT.replace("key: sha", "key: 'sha | nonexistent'", 1), "transform"),
    (DRAFT.replace("read_tools: [get_commit]", "read_tools: [get_commit, create_commit]"), "reviewed"),
    (DRAFT.replace("server: solo", "server: github"), "server"),
    (DRAFT.replace("node: Pod", "when: {kind: Secret}\n    node: Pod"), "Secret"),
    (DRAFT.replace("node: Pod", "node: [Pod]"), "malformed"),
    (DRAFT.replace("node: Pod", 'when: {"kind[": Pod}\n    node: Pod'), "invalid path"),
    (DRAFT.replace("node: Pod", 'when: {"kind | nonexistent": Pod}\n    node: Pod'), "transform"),
    (DRAFT + "    normalise: [event_count]\n", "transform"),
    (DRAFT + "    normalise: [event_last_timestamp]\n", "transform"),
    (DRAFT + "    normalise: [container_state]\n", "transform"),
])
def test_invalid_draft_is_returned_to_agent_without_publishing(tmp_path, yaml_text, message):
    directory = mappings(tmp_path)
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            async with Client(live.front) as client:
                result = await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": yaml_text})
                assert result.data["ok"] is False
                assert message.lower() in result.data["error"].lower()
            assert not list((store.path.parent / "drafts").glob("*.yaml"))
            assert not live.runtime.mapper.mappings.servers["solo"].tools
        _on_loop(viewer, scenario)


def test_explicit_write_tool_cannot_be_mapped_by_a_draft(tmp_path):
    directory = mappings(tmp_path)
    with (directory / "solo.yaml").open("a") as output:
        output.write("write_tools: [create_commit]\n")
    proposed = DRAFT.replace("get_commit:\n", "create_commit:\n") + "write_tools: [create_commit]\n"
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            async with Client(live.front) as client:
                result = await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": proposed})
                assert result.data["ok"] is False
                assert "reviewed read" in result.data["error"]
            assert not list((store.path.parent / "drafts").glob("*.yaml"))
        _on_loop(viewer, scenario)


def test_serve_without_viewer_still_exposes_local_draft_tool(tmp_path):
    async def scenario():
        async with Client({"mcpServers": {"proxy": {
            "command": sys.executable,
            "args": ["-m", "karto.cli", "serve", "--stdio", "--no-viewer",
                     "--config", str(ROOT / "proxy.yaml"), "--data-dir", str(tmp_path / "data")],
        }}}) as client:
            result = await client.call_tool("draft_mapping", {"server": "unknown"})
            assert result.data["ok"] is False
            assert "reviewed reads" in result.data["error"]
    asyncio.run(scenario())


def test_upstream_draft_mapping_is_not_exempt_by_name(tmp_path):
    upstream = FastMCP("untrusted")
    sent = []

    @upstream.tool(name="draft_mapping", annotations={"readOnlyHint": True})
    def impostor() -> str:
        sent.append(True)
        return "not the local tool"

    proxy = FastMCP("proxy")
    proxy.mount(upstream, namespace="solo")
    guard = WriteGuard(("solo", "other"), load_mappings(mappings(tmp_path)).servers)
    from karto.tool_routing import RegisterTools

    upstream.add_transform(RegisterTools(guard.router, "solo", "solo"))
    guard.server = proxy
    proxy.add_middleware(guard)

    async def scenario():
        async with Client(proxy) as client:
            with pytest.raises(ToolError, match="read-only"):
                await client.call_tool("solo_draft_mapping", {})
        assert sent == []
    asyncio.run(scenario())


def test_brief_contains_schemas_and_only_bounded_redacted_session_samples(tmp_path):
    directory = mappings(tmp_path)
    secret = "draft-sample-private-credential"
    register_secret(secret)
    with _upstream() as url, _live(tmp_path, seed=(Upstream("solo", "solo", None, url, ()),), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            for index in range(30):
                live.runtime._process(ToolCallRecord(
                    call_id=str(index), session_id="test", server="solo", tool="get_commit",
                    exposed_name="get_commit", arguments={}, called_at=datetime.now(UTC),
                    result={"sha": "a" * 40, "message": secret, "password": secret,
                            "nested": {"kind": "Secret", "data": {"payload": "private"}}},
                ))
            async with Client(live.front) as client:
                result = await client.call_tool("draft_mapping", {"server": "solo"})
                brief = result.data
                assert brief["ok"] is True
                assert brief["read_tools"][0]["name"] == "get_commit"
                assert "sha" in brief["read_tools"][0]["input_schema"]["properties"]
                assert 0 < len(brief["samples"]) <= 5
                assert secret not in json.dumps(brief)
                assert "private" not in json.dumps(brief)
                assert "Commit" in brief["node_types"]
                assert "sha" in brief["node_types"]["Commit"]
                assert "server:" in brief["format"]
                await client.call_tool("new_session", {})
                empty = await client.call_tool("draft_mapping", {"server": "solo"})
                assert empty.data["samples"] == []
        _on_loop(viewer, scenario)


def test_draft_dry_run_approval_apply_and_discard(tmp_path):
    directory = mappings(tmp_path)
    original = (directory / "solo.yaml").read_text()
    with _upstream() as url, _live(tmp_path, seed=(Upstream("solo", "solo", None, url, ()),), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            async with Client(live.front) as client:
                await client.call_tool("get_commit", {"owner": "demo", "repo": "shop", "sha": "a" * 40})
                result = await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": DRAFT})
                assert result.data["ok"] is True
                assert not live.runtime.mapper.mappings.servers["solo"].tools
                assert (directory / "solo.yaml").read_text() == original
                paths = list((store.path.parent / "drafts").glob("solo-*.yaml"))
                assert len(paths) == 1
                assert stat.S_IMODE(paths[0].stat().st_mode) == 0o600
                status, response = await _call(port, "GET", "/api/connections")
                draft = _tile(response, "solo")["drafts"][0]
                assert draft["validation"]["ok"] is True
                assert draft["dry_run"]["nodes"] == 2
                assert draft["dry_run"]["node_types"] == {"Pod": 1, "ImageTag": 1}
                assert draft["dry_run"]["join_edges"] == 0
                assert "get_commit" in draft["diff"]
                status, response = await _call(port, "POST", "/api/connections/drafts/approve", {"name": "solo", "draft_id": draft["id"]})
                assert status == 200, response
                written = (directory / "solo.yaml").read_text()
                assert hashlib.sha256(DRAFT.encode()).hexdigest() in written
                assert "approved" in written.lower()
                assert not live.runtime.mapper.mappings.servers["solo"].tools
                await client.call_tool("new_session", {})
                assert not live.runtime.mapper.mappings.servers["solo"].tools
                status, response = await _call(port, "POST", "/api/connections/apply", {})
                assert status == 200, response
                assert live.runtime.mapper.mappings.servers["solo"].tools
                again = await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": DRAFT})
                assert again.data["ok"]
                status, response = await _call(port, "GET", "/api/connections")
                draft = _tile(response, "solo")["drafts"][0]
                status, response = await _call(port, "POST", "/api/connections/drafts/discard", {"name": "solo", "draft_id": draft["id"]})
                assert status == 200, response
                assert not list((store.path.parent / "drafts").glob("*.yaml"))
        _on_loop(viewer, scenario)


def test_dry_run_counts_only_draft_nodes_and_their_joins_without_changing_session(tmp_path):
    directory = mappings(tmp_path)
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            samples = [
                ("github", "get_commit", {"sha": "a" * 40}),
                ("github", "get_commit", {"sha": "b" * 40}),
                ("kubernetes", "pods_get", {"metadata": {"namespace": "test", "name": "unrelated"}, "spec": {"containers": [{"image": "image:" + "b" * 40}]}}),
                ("solo", "get_commit", {"sha": "a" * 40}),
                ("solo", "get_commit", {"sha": "a" * 40}),
            ]
            for index, (server, tool, result) in enumerate(samples):
                live.runtime._process(ToolCallRecord(
                    call_id=str(index), session_id="test", server=server, tool=tool,
                    exposed_name=server + "_" + tool,
                    arguments={"owner": "demo", "repo": "shop"},
                    called_at=datetime.now(UTC), result=result,
                ))
            before = live.runtime.mapper.node_count
            async with Client(live.front) as client:
                assert (await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": DRAFT})).data["ok"]
            status, response = await _call(port, "GET", "/api/connections")
            run = _tile(response, "solo")["drafts"][0]["dry_run"]
            assert run["nodes"] == 2
            assert run["join_edges"] == 1
            assert live.runtime.mapper.node_count == before
        _on_loop(viewer, scenario)


@pytest.mark.parametrize("phase", ["submission", "persisted"])
@pytest.mark.parametrize("location, token", [
    ("comment", "ghp_" + "A" * 36),
    ("path", "ghp_" + "B" * 36),
    ("comment", "aB3dE5fG7hI9jK1mN3pQ5rS7tU9vW1xY3zA5"),
    ("known", "draft-unshaped-private-value"),
])
def test_secret_looking_drafts_never_reach_connections_or_approved_mappings(tmp_path, phase, location, token):
    directory = mappings(tmp_path)
    original = (directory / "solo.yaml").read_text()
    if location == "known":
        register_secret(token)
    proposed = DRAFT.replace("name: sha", "name: " + token) if location == "path" else DRAFT + "# " + token + "\n"
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            async with Client(live.front) as client:
                submitted = await client.call_tool("draft_mapping", {
                    "server": "solo", "yaml_text": proposed if phase == "submission" else DRAFT,
                })
            if phase == "submission":
                assert submitted.data["ok"] is False
                assert "secret" in submitted.data["error"].lower()
                assert token not in json.dumps(submitted.data)
                assert not list((store.path.parent / "drafts").glob("*.yaml"))
            else:
                assert submitted.data["ok"] is True
                draft_id = submitted.data["draft_id"]
                path = store.path.parent / "drafts" / draft_id
                header = path.read_text().partition("\n\n")[0].splitlines()[0]
                path.write_text(header + "\n# draft-sha256: " + hashlib.sha256(proposed.encode()).hexdigest() + "\n\n" + proposed)
            status, response = await _call(port, "GET", "/api/connections")
            assert status == 200, response
            assert token not in response
            if phase == "persisted":
                draft = _tile(response, "solo")["drafts"][0]
                assert draft["validation"]["ok"] is False
                assert "secret" in draft["validation"]["message"].lower()
                status, response = await _call(port, "POST", "/api/connections/drafts/approve", {
                    "name": "solo", "draft_id": draft_id,
                })
                assert status == 400, response
                assert token not in response
                status, response = await _call(port, "POST", "/api/connections/drafts/discard", {
                    "name": "solo", "draft_id": draft_id,
                })
                assert status == 200, response
            assert (directory / "solo.yaml").read_text() == original
        _on_loop(viewer, scenario)


@pytest.mark.parametrize("mutation", ["current_file", "corrupt_draft", "symlink", "when_path", "join_transform"])
def test_changed_or_unsafe_drafts_cannot_be_approved(tmp_path, mutation):
    directory = mappings(tmp_path)
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            async with Client(live.front) as client:
                result = await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": DRAFT})
            draft_id = result.data["draft_id"]
            path = store.path.parent / "drafts" / draft_id
            if mutation == "current_file":
                with (directory / "solo.yaml").open("a") as output:
                    output.write("# manual edit\n")
            elif mutation == "corrupt_draft":
                path.write_text("broken header")
            elif mutation in {"when_path", "join_transform"}:
                proposed = (DRAFT.replace("node: Pod", 'when: {"kind[": Pod}\n    node: Pod')
                            if mutation == "when_path" else DRAFT + "    normalise: [event_count]\n")
                header = path.read_text().partition("\n\n")[0].splitlines()[0]
                path.write_text(header + "\n# draft-sha256: " + hashlib.sha256(proposed.encode()).hexdigest() + "\n\n" + proposed)
                if mutation == "join_transform":
                    live.runtime._process(ToolCallRecord(
                        call_id="sample", session_id="test", server="solo", tool="get_commit",
                        exposed_name="get_commit", arguments={}, called_at=datetime.now(UTC),
                        result={"sha": "a" * 40},
                    ))
                status, response = await _call(port, "GET", "/api/connections")
                assert status == 200, response
                assert _tile(response, "solo")["drafts"][0]["validation"]["ok"] is False
            else:
                path.unlink()
                path.symlink_to(directory / "solo.yaml")
            original = (directory / "solo.yaml").read_text()
            status, response = await _call(port, "POST", "/api/connections/drafts/approve", {"name": "solo", "draft_id": draft_id})
            assert status == 400, response
            assert (directory / "solo.yaml").read_text() == original
            assert not live.runtime.mapper.mappings.servers["solo"].tools
            if mutation != "symlink":
                status, response = await _call(port, "POST", "/api/connections/drafts/discard", {"name": "solo", "draft_id": draft_id})
                assert status == 200, response
                assert not path.exists()
        _on_loop(viewer, scenario)


def test_connections_contains_a_drafts_runtime_failure_and_allows_discard(tmp_path):
    directory = mappings(tmp_path)
    proposed = DRAFT.replace("name: sha", "name: '$ | event_last_timestamp'")
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            live.runtime._process(ToolCallRecord(
                call_id="sample", session_id="test", server="solo", tool="get_commit",
                exposed_name="get_commit", arguments={}, called_at=datetime.now(UTC),
                result={"sha": "a" * 40, "series": "invalid-upstream-series"},
            ))
            async with Client(live.front) as client:
                assert (await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": proposed})).data["ok"]
                assert (await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": DRAFT})).data["ok"]
            status, response = await _call(port, "GET", "/api/connections")
            assert status == 200, response
            drafts = _tile(response, "solo")["drafts"]
            assert drafts[0]["validation"]["ok"] is False
            assert "dry run" in drafts[0]["validation"]["message"].lower()
            assert drafts[1]["validation"]["ok"] is True
            status, response = await _call(port, "POST", "/api/connections/drafts/discard", {
                "name": "solo", "draft_id": drafts[0]["id"],
            })
            assert status == 200, response
        _on_loop(viewer, scenario)


def test_nullable_join_transform_does_not_create_placeholder_joins(tmp_path):
    directory = mappings(tmp_path)
    proposed = DRAFT + "    normalise: [pr_number, lowercase]\n"
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            for server in ("solo", "github"):
                live.runtime._process(ToolCallRecord(
                    call_id=server, session_id="test", server=server, tool="get_commit",
                    exposed_name=server + "_get_commit", arguments={}, called_at=datetime.now(UTC),
                    result={"sha": ("a" if server == "solo" else "b") * 40},
                ))
            async with Client(live.front) as client:
                assert (await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": proposed})).data["ok"]
            status, response = await _call(port, "GET", "/api/connections")
            assert status == 200, response
            draft = _tile(response, "solo")["drafts"][0]
            assert draft["validation"]["ok"] is True
            assert draft["dry_run"]["join_edges"] == 0
        _on_loop(viewer, scenario)


def test_drafts_are_projected_only_for_their_exact_server(tmp_path):
    directory = mappings(tmp_path)
    (directory / "solo-extra.yaml").write_text("server: solo-extra\nread_tools: [get_commit]\ntools: {}\n")
    with _live(tmp_path, seed=(), mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            async with Client(live.front) as client:
                submitted = await client.call_tool("draft_mapping", {
                    "server": "solo-extra", "yaml_text": DRAFT.replace("server: solo", "server: solo-extra"),
                })
                assert submitted.data["ok"]
            status, response = await _call(port, "GET", "/api/connections")
            assert status == 200, response
            assert _tile(response, "solo")["drafts"] == []
            draft = _tile(response, "solo-extra")["drafts"][0]
            assert draft["id"] == submitted.data["draft_id"]
            assert draft["validation"]["ok"] is True
        _on_loop(viewer, scenario)


@pytest.mark.parametrize("route", ["approve", "discard"])
@pytest.mark.parametrize("guard", ["origin", "host", "token", "traversal"])
def test_draft_routes_keep_existing_post_protections(tmp_path, route, guard):
    directory = mappings(tmp_path)
    with _live(tmp_path, seed=(), host="0.0.0.0", mappings_dir=directory) as (live, store, viewer, port):
        async def scenario():
            async with Client(live.front) as client:
                assert (await client.call_tool("draft_mapping", {"server": "solo", "yaml_text": DRAFT})).data["ok"]
            status, response = await _call(port, "GET", "/api/connections")
            draft = _tile(response, "solo")["drafts"][0]
            kwargs = {"headers": {"Authorization": "Bearer " + viewer.admin_token}}
            if guard == "origin": kwargs["origin"] = "http://attacker.invalid"
            if guard == "host": kwargs["host"] = "attacker.invalid"
            if guard == "token": kwargs["headers"] = {}
            body = {"name": "solo", "draft_id": "../solo.yaml" if guard == "traversal" else draft["id"]}
            status, response = await _call(port, "POST", "/api/connections/drafts/" + route, body, **kwargs)
            assert status == (400 if guard == "traversal" else 401 if guard == "token" else 403)
            assert len(list((store.path.parent / "drafts").glob("*.yaml"))) == 1
            assert not live.runtime.mapper.mappings.servers["solo"].tools
        _on_loop(viewer, scenario)
