"""new_session: a fresh graph per incident, from the MCP tool or the endpoint.

Reuses the Connections test harness: the owner loop runs on the test's main
thread and HTTP requests go out from worker threads.
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastmcp import Client

from karto.config import build_runtime
from karto.connections import ConnectionsAPI
from karto.viewer import ViewerServer
from test_connections import ROOT, _call, _live, _on_loop

ROUTE = "/api/session/new"
GH_TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
COMMITS = ("github_list_commits", {"owner": "demo", "repo": "shop"})
SHAPE = {"previous_run_id", "run_id", "evidence_dir", "join_stats_written"}


async def _investigate(client):
    await client.call_tool(
        "github_pull_request_read",
        {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
    )
    await client.call_tool(*COMMITS)
    await client.call_tool("kubernetes_pods_list", {})
    return await client.call_tool(
        "graph_path", {"start": "PullRequest:42", "end_type": "Pod"}
    )


def _session_record(evidence, run_id):
    return json.loads((evidence / run_id / "session.json").read_text())


def test_endpoint_then_tool_each_start_a_fresh_session(tmp_path):
    evidence = tmp_path / "evidence"
    with _live(tmp_path) as (live, store, server, port):
        first = live.runtime.run_id

        async def scenario():
            async with Client(live.front) as client:
                assert (await _investigate(client)).structured_content["found"]
                status, body = await _call(port, "POST", ROUTE, {"reason": "alert 1"})
                graph = json.loads((await _call(port, "GET", "/api/graph"))[1])
                second_answer = await _investigate(client)
                tool = await client.call_tool("new_session", {"reason": "alert 2"})
                graph2 = json.loads((await _call(port, "GET", "/api/graph"))[1])
                third_answer = await _investigate(client)
                return status, json.loads(body), graph, second_answer, tool, graph2, third_answer

        status, by_http, graph, second_answer, tool, graph2, third_answer = _on_loop(
            server, scenario
        )
        by_tool = tool.structured_content
        assert status == 200
        for result, previous in ((by_http, first), (by_tool, by_http["run_id"])):
            assert set(result) == SHAPE and result["join_stats_written"] is True
            assert result["previous_run_id"] == previous != result["run_id"]
            assert result["evidence_dir"] == str(evidence / result["run_id"])
            # The old session's join_stats were written and its answers kept.
            assert (evidence / previous / "join_stats.jsonl").is_file()
            checked = json.loads((evidence / previous / "checked.json").read_text())
            assert checked["node_counts"]["Pod"] == 6
            assert checked["ended_at"] >= checked["started_at"]
            assert (evidence / previous / "answers.jsonl").is_file()
            record = _session_record(evidence, result["run_id"])
            assert record["previous_run_id"] == previous
            assert record["record"] == "session_reset" and record["reset_at"]
        assert _session_record(evidence, by_http["run_id"])["reason"] == "alert 1"
        assert _session_record(evidence, by_tool["run_id"])["trigger"] == "new_session"
        assert graph["session_id"] == by_http["run_id"] and graph["node_count"] == 0
        assert graph2["session_id"] == by_tool["run_id"] and graph2["node_count"] == 0
        # graph_path works on each new session and writes to its own ledger.
        assert second_answer.structured_content["found"]
        assert third_answer.structured_content["found"]
        assert (evidence / by_tool["run_id"] / "answers.jsonl").is_file()
        assert live.runtime.run_id == by_tool["run_id"]
        assert server.reader.runtime is live.runtime


def test_concurrent_resets_all_settle(tmp_path):
    with _live(tmp_path) as (live, store, server, port):
        @live.front.tool
        async def slow() -> str:
            await asyncio.sleep(1)
            return "done"

        async def scenario():
            async with Client(live.front) as client:
                in_flight = asyncio.create_task(client.call_tool("slow", {}))
                await asyncio.sleep(0.2)
                resets = [
                    asyncio.create_task(client.call_tool("new_session", {})),
                    asyncio.create_task(_call(port, "POST", "/api/connections/apply", {})),
                    asyncio.create_task(_call(port, "POST", ROUTE, {})),
                    asyncio.create_task(client.call_tool("new_session", {})),
                ]
                waiting = asyncio.create_task(client.call_tool("slow", {}))
                return await asyncio.wait_for(
                    asyncio.gather(in_flight, *resets, waiting), 60
                )

        first, tool_a, apply, http_new, tool_b, second = _on_loop(server, scenario)
        assert first.content[0].text == "done" and second.content[0].text == "done"
        assert apply[0] == 200 and http_new[0] == 200
        news = [tool_a.structured_content, json.loads(http_new[1]), tool_b.structured_content]
        # Serialized: run IDs are all distinct and the live one is the last.
        assert len({r["run_id"] for r in news}) == 3
        assert live.runtime.run_id in {r["run_id"] for r in news} | {
            json.loads(apply[1])["session_id"]
        }
        assert not live.gate.held
        assert server.reader.runtime is live.runtime


def test_unwritable_old_ledger_keeps_the_session(tmp_path):
    with _live(tmp_path) as (live, store, server, port):
        old = live.runtime
        ledger = tmp_path / "evidence" / old.run_id
        ledger.mkdir(parents=True)
        ledger.chmod(0o500)

        async def scenario():
            async with Client(live.front) as client:
                await client.call_tool(*COMMITS)
                status, body = await _call(port, "POST", ROUTE, {"reason": "x"})
                tool = await client.call_tool("new_session", {}, raise_on_error=False)
                assert not live.gate.held
                again = await client.call_tool("kubernetes_pods_list", {})
                graph = json.loads((await _call(port, "GET", "/api/graph"))[1])
                ledger.chmod(0o700)
                retry = await client.call_tool("new_session", {})
                return status, json.loads(body), tool, again, graph, retry

        try:
            status, body, tool, again, graph, retry = _on_loop(server, scenario)
        finally:
            ledger.chmod(0o700)
        safe = ("new_session failed, session unchanged: the session's "
                "evidence could not be written")
        assert status == 400 and body == {"error": safe}
        assert tool.is_error and tool.content[0].text == safe
        assert again.content and graph["session_id"] == old.run_id
        assert graph["node_count"] > 6  # commits and pods both mapped into it
        # Only the retry created a new session directory.
        dirs = {p.name for p in (tmp_path / "evidence").iterdir()}
        assert dirs == {old.run_id, retry.structured_content["run_id"]}
        assert (ledger / "join_stats.jsonl").is_file() and old._closed


def test_endpoint_checks_host_origin_and_admin_token(tmp_path):
    with _live(tmp_path) as (live, store, server, port):
        first = live.runtime.run_id

        async def scenario():
            assert (await _call(port, "POST", ROUTE, {}, host=f"evil.example:{port}"))[0] == 403
            assert (await _call(port, "POST", ROUTE, {}, origin="http://evil.example"))[0] == 403
            assert (await _call(port, "POST", ROUTE, {"reason": 7}))[0] == 400
            assert (await _call(port, "GET", ROUTE))[0] == 404

        _on_loop(server, scenario)
        assert live.runtime.run_id == first

    with _live(tmp_path / "lan", host="0.0.0.0") as (live, store, server, port):
        token = server.admin_token

        async def lan():
            assert (await _call(port, "POST", ROUTE, {}))[0] == 401
            return await _call(port, "POST", ROUTE, {},
                               headers={"Authorization": f"Bearer {token}"})

        assert _on_loop(server, lan)[0] == 200


def test_demo_refuses_new_session(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    server = ViewerServer(runtime, port=0, connections=ConnectionsAPI(runtime=runtime))
    server.start()
    try:
        async def scenario():
            return await _call(server.address[1], "POST", ROUTE, {})

        assert _on_loop(server, scenario)[0] == 403
    finally:
        server.stop()
        runtime.close()


def test_reason_is_redacted_everywhere(tmp_path, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    evidence = tmp_path / "evidence"
    with _live(tmp_path) as (live, store, server, port):
        async def scenario():
            async with Client(live.front) as client:
                tool = await client.call_tool(
                    "new_session", {"reason": f"alert with {GH_TOKEN}"})
            status, body = await _call(port, "POST", ROUTE, {"reason": GH_TOKEN})
            return tool, status, body

        tool, status, body = _on_loop(server, scenario)
        assert status == 200
        run_ids = [tool.structured_content["run_id"], json.loads(body)["run_id"]]
        stored = [_session_record(evidence, run_id)["reason"] for run_id in run_ids]
        assert stored[0].startswith("alert with ") and GH_TOKEN not in stored[0]
        texts = [body, json.dumps(tool.structured_content), caplog.text,
                 *capfd.readouterr()]
        texts += [p.read_text(errors="replace") for p in evidence.rglob("*.json*")]
        assert all(GH_TOKEN not in text for text in texts)


def test_invalid_reason_gives_a_fixed_error_without_echoing_input(tmp_path, caplog, capfd):
    # FastMCP's own argument validation echoes the whole input value; the
    # tool's arguments are checked first, with a fixed message.
    from karto.connections import REASON_ERROR

    caplog.set_level(logging.DEBUG)
    bad = [{"reason": [GH_TOKEN]}, {"reason": {"k": GH_TOKEN}}, {"reason": 7},
           {"reason": "ok", "other": GH_TOKEN}]
    with _live(tmp_path) as (live, store, server, port):
        first = live.runtime.run_id

        async def scenario():
            texts = []
            async with Client(live.front) as client:
                for args in bad:
                    result = await client.call_tool("new_session", args, raise_on_error=False)
                    assert result.is_error and result.content[0].text == REASON_ERROR
                    texts.append(result.content[0].text)
            for args in bad[:3]:
                status, body = await _call(port, "POST", ROUTE, args)
                assert status == 400 and json.loads(body) == {"error": REASON_ERROR}
                texts.append(body)
            return texts

        texts = _on_loop(server, scenario)
        assert live.runtime.run_id == first
    texts += [caplog.text, *capfd.readouterr()]
    assert all(GH_TOKEN not in text for text in texts)


def _bad_graph_path_calls():
    base = {"start": "PullRequest:42", "end_type": "Pod"}
    calls = []
    for arg in ("start", "end", "end_type", "max_hops", "question"):
        for value in ([GH_TOKEN], {"k": GH_TOKEN}, 7, GH_TOKEN):
            if arg == "max_hops" and value == 7:
                continue  # a valid max_hops
            args = {k: v for k, v in base.items() if not (arg == "end" and k == "end_type")}
            args[arg] = value
            calls.append(args)
    calls.append({**base, "other": GH_TOKEN})
    calls.append({**base, GH_TOKEN: 1})
    return calls


def test_graph_path_invalid_arguments_never_echo_input(tmp_path, caplog, capfd):
    # Through the serve front (call gate + provider) and the runtime proxy
    # alone (as in the demo): a wrong type or an unexpected key gets a fixed,
    # secret-free error; a valid call is unchanged.
    from karto.graph_tools import GRAPH_PATH_ARGS_ERROR

    caplog.set_level(logging.DEBUG)
    texts, fixed = [], 0
    with _live(tmp_path) as (live, store, server, port):
        async def scenario():
            nonlocal fixed
            results = []
            for target in (live.front, live.runtime.proxy):
                async with Client(target) as client:
                    results.append(await _investigate(client))
                    for args in _bad_graph_path_calls():
                        result = await client.call_tool(
                            "graph_path", args, raise_on_error=False)
                        # A token-shaped question string is valid (and redacted).
                        assert result.is_error or args.get("question") == GH_TOKEN, args
                        texts.append(json.dumps([c.model_dump() for c in result.content]))
                        fixed += result.content[0].text == GRAPH_PATH_ARGS_ERROR
            return results

        valid = _on_loop(server, scenario)
    assert all(r.structured_content["found"] for r in valid)
    # Every schema rejection (and the extra keys) uses the fixed message.
    assert fixed >= 2 * 15
    texts += [caplog.text, *capfd.readouterr()]
    texts += [p.read_text(errors="replace") for p in tmp_path.rglob("*.json*")]
    assert all(GH_TOKEN not in text for text in texts)
