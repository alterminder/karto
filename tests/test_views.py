"""Tests for named graph views ("lenses") across MCP, CLI, live viewer and static replay."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import http.client
import html
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastmcp import Client

from karto.cli import main
from karto.config import build_runtime
from karto.demo import Demo
from karto.graph import SessionGraph
from karto.graph_query import GraphQueryError, GraphQueryTool
from karto.mapper import Mapper
from karto.viewer import ViewerServer
from karto.views import VIEWS, compute_views, list_views, run_view_over_run, view_ids

ROOT = Path(__file__).resolve().parents[1]
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


def _seed_sample_graph(graph: SessionGraph) -> None:
    """Small Relate store exercising all four named views, including GitOps and unlinked nodes."""
    graph.upsert_tool_call(
        "c1",
        src_server="kubernetes",
        src_tool="pods_list",
        called_at="2026-11-15T10:00:00Z",
        mapping_rev="r1",
    )
    graph.upsert_tool_call(
        "c2",
        src_server="github",
        src_tool="list_commits",
        called_at="2026-11-15T10:01:00Z",
        mapping_rev="r1",
    )
    graph.upsert_tool_call(
        "c3",
        src_server="grafana",
        src_tool="alerting_rules_read",
        called_at="2026-11-15T10:02:00Z",
        mapping_rev="r1",
    )
    # Records
    graph.upsert_node("Pod", "shop/checkout", {"name": "checkout", "namespace": "shop"})
    graph.upsert_node("Pod", "shop/orphan", {"name": "orphan", "namespace": "shop"})
    graph.upsert_node("Alert", "UnlinkedAlert/shop/missing", {"name": "UnlinkedAlert"})
    graph.upsert_node("ImageTag", "img:abc", {"tag": "abc"})
    graph.upsert_node("Commit", "demo/shop@abc", {"sha": "abc"})
    graph.upsert_node("PullRequest", "demo/shop#42", {"number": 42})
    graph.upsert_node("Freight", "mcgp/f1", {"name": "f1"})
    graph.upsert_node("Stage", "karto/prod", {"name": "prod"})
    graph.upsert_node("Application", "argocd/shop", {"name": "shop"})
    # LedgerMeta must never show up in unlinked-records
    graph.upsert_node("LedgerMeta", "ledger", {"schema_version": 2})

    # OBSERVED edges
    graph.observe("c1", "Pod", "shop/checkout")
    graph.observe("c1", "Pod", "shop/orphan")
    graph.observe("c1", "ImageTag", "img:abc")
    graph.observe("c2", "Commit", "demo/shop@abc")
    graph.observe("c2", "PullRequest", "demo/shop#42")
    graph.observe("c3", "Alert", "UnlinkedAlert/shop/missing")

    # Direct (same-call) edges
    graph.upsert_edge("Pod", "shop/checkout", "ImageTag", "img:abc", "RUNS_IMAGE", "c1")
    graph.upsert_edge("Commit", "demo/shop@abc", "PullRequest", "demo/shop#42", "MERGED_VIA", "c2")
    graph.upsert_edge("Stage", "karto/prod", "Freight", "mcgp/f1", "RUNS_FREIGHT", "c1")
    graph.upsert_edge("Application", "argocd/shop", "Pod", "shop/checkout", "MANAGES", "c1")

    # Cross-server join edges (carry join_key)
    graph.upsert_edge(
        "ImageTag",
        "img:abc",
        "Commit",
        "demo/shop@abc",
        "BUILT_FROM",
        "c2",
        {"join_key": "ImageTag.tag -> Commit.sha", "join_value": "abc"},
    )
    graph.upsert_edge(
        "Freight",
        "mcgp/f1",
        "ImageTag",
        "img:abc",
        "PROMOTES_IMAGE",
        "c1",
        {"join_key": "Freight.images -> ImageTag.tag", "join_value": "img:abc"},
    )


def test_all_four_views_return_expected_ids_on_relate_store():
    assert list(VIEWS) == [
        "cross-server-links",
        "what-each-call-saw",
        "unlinked-records",
        "change-chain",
    ]
    with SessionGraph() as graph:
        _seed_sample_graph(graph)
        mapper = Mapper.from_directory(graph, ROOT / "mappings")
        tool = GraphQueryTool(graph, mapper)

        cross = tool(view="cross-server-links")
        assert cross["view"] == "cross-server-links"
        assert cross["cypher"] == VIEWS["cross-server-links"].cypher
        assert view_ids("cross-server-links", cross["rows"]) == {
            "nodes": ["Commit:demo/shop@abc", "Freight:mcgp/f1", "ImageTag:img:abc"],
            "edges": [
                "BUILT_FROM|ImageTag:img:abc|Commit:demo/shop@abc",
                "PROMOTES_IMAGE|Freight:mcgp/f1|ImageTag:img:abc",
            ],
        }

        saw = tool(view="what-each-call-saw")
        assert [r["call_id"] for r in saw["rows"]] == ["c1", "c2", "c3"]
        saw_ids = view_ids("what-each-call-saw", saw["rows"])
        assert set(saw_ids["nodes"]) == {
            "ToolCall:c1",
            "ToolCall:c2",
            "ToolCall:c3",
            "Pod:shop/checkout",
            "Pod:shop/orphan",
            "ImageTag:img:abc",
            "Commit:demo/shop@abc",
            "PullRequest:demo/shop#42",
            "Alert:UnlinkedAlert/shop/missing",
        }
        assert set(saw_ids["edges"]) == {
            "OBSERVED|ToolCall:c1|Pod:shop/checkout",
            "OBSERVED|ToolCall:c1|Pod:shop/orphan",
            "OBSERVED|ToolCall:c1|ImageTag:img:abc",
            "OBSERVED|ToolCall:c2|Commit:demo/shop@abc",
            "OBSERVED|ToolCall:c2|PullRequest:demo/shop#42",
            "OBSERVED|ToolCall:c3|Alert:UnlinkedAlert/shop/missing",
        }

        unlinked = tool(view="unlinked-records")
        assert view_ids("unlinked-records", unlinked["rows"]) == {
            "nodes": ["Alert:UnlinkedAlert/shop/missing", "Pod:shop/orphan"],
            "edges": [],
        }

        chain = tool(view="change-chain")
        assert view_ids("change-chain", chain["rows"]) == {
            "nodes": [
                "Application:argocd/shop",
                "Commit:demo/shop@abc",
                "Freight:mcgp/f1",
                "ImageTag:img:abc",
                "PullRequest:demo/shop#42",
                "Stage:karto/prod",
            ],
            "edges": [
                "BUILT_FROM|ImageTag:img:abc|Commit:demo/shop@abc",
                "MERGED_VIA|Commit:demo/shop@abc|PullRequest:demo/shop#42",
                "PROMOTES_IMAGE|Freight:mcgp/f1|ImageTag:img:abc",
                "RUNS_FREIGHT|Stage:karto/prod|Freight:mcgp/f1",
            ],
        }

        # compute_views helper matches GraphQueryTool results
        computed = compute_views(graph)
        assert set(computed) == set(VIEWS)
        assert computed["cross-server-links"]["edges"] == view_ids(
            "cross-server-links", cross["rows"]
        )["edges"]
        assert computed["change-chain"]["edges"] == view_ids("change-chain", chain["rows"])["edges"]


def test_graph_query_view_validation_and_readonly_guard_preserved():
    with SessionGraph() as graph:
        _seed_sample_graph(graph)
        mapper = Mapper.from_directory(graph, ROOT / "mappings")
        tool = GraphQueryTool(graph, mapper)

        with pytest.raises(GraphQueryError) as exc:
            tool(view="not-a-view")
        msg = str(exc.value)
        for name in VIEWS:
            assert name in msg

        with pytest.raises(GraphQueryError, match="not both"):
            tool(query="MATCH (n) RETURN n", view="cross-server-links")

        with pytest.raises(GraphQueryError, match="no params"):
            tool(view="cross-server-links", params={"x": 1})

        with pytest.raises(GraphQueryError):
            tool()

        # Read-only guard still refuses writes
        with pytest.raises(GraphQueryError, match="write clauses"):
            tool(query="CREATE (n:Rogue {key: 'bad'}) RETURN n")
        with pytest.raises(GraphQueryError, match="write clauses"):
            tool(query="MATCH (n) DETACH DELETE n")


def test_mcp_graph_query_tool_lists_views_and_runs_them(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            tools = {t.name: t for t in await client.list_tools()}
            desc = tools["graph_query"].description or ""
            for name in VIEWS:
                assert name in desc

            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("kubernetes_pods_list", {})

            res = await client.call_tool("graph_query", {"view": "cross-server-links"})
            data = res.structured_content
            assert data["view"] == "cross-server-links"
            assert data["cypher"] == VIEWS["cross-server-links"].cypher
            assert data["row_count"] >= 1
            assert any(r["edge_type"] == "BUILT_FROM" for r in data["rows"])

            bad = await client.call_tool(
                "graph_query", {"view": "nope"}, raise_on_error=False
            )
            assert bad.is_error
            err_text = " ".join(getattr(c, "text", "") for c in bad.content)
            for name in VIEWS:
                assert name in err_text

    try:
        asyncio.run(scenario())
    finally:
        runtime.close()


def test_cli_views_list_and_run_over_recorded_run(tmp_path, capsys):
    # 1. Listing works without an evidence dir
    assert main(["views"]) == 0
    out = capsys.readouterr().out
    for name, view in VIEWS.items():
        assert name in out
        assert view.description in out
        assert view.cypher.splitlines()[0] in out

    assert main(["views", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [v["name"] for v in listed["views"]] == list(VIEWS)

    # 2. Run a demo to produce a real recorded run with digest-verified path_*.rl files
    ev_dir = tmp_path / "evidence"
    demo = Demo(ROOT / "proxy.yaml", ev_dir, step_delay=0.0)
    try:
        with capsys.disabled():
            asyncio.run(demo.scenario())
        run_id = demo.runtime.run_id
    finally:
        demo.runtime.close()

    assert main(["views", "cross-server-links", "--evidence-dir", str(ev_dir), "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["view"] == "cross-server-links"
    assert result["run_id"] == run_id
    assert result["cypher"] == VIEWS["cross-server-links"].cypher
    assert result["path_files"]
    assert any(e.startswith("BUILT_FROM|") for e in result["edges"])

    # --session alias works identically
    assert main(["views", "change-chain", "--evidence-dir", str(ev_dir), "--session", run_id]) == 0
    plain = capsys.readouterr().out
    assert "change-chain" in plain
    assert VIEWS["change-chain"].cypher.splitlines()[0] in plain

    # 3. Tampered path files are skipped and never queried
    run_dir = ev_dir / run_id
    for rl in run_dir.glob("path_*.rl"):
        rl.write_bytes(rl.read_bytes() + b"tampered")
    assert main(["views", "cross-server-links", "--evidence-dir", str(ev_dir)]) == 1
    err = capsys.readouterr().err
    assert "no verified path exports" in err

    # 4. Symlinked run dir is refused
    other_run = "f" * 32
    (ev_dir / other_run).symlink_to(run_dir, target_is_directory=True)
    assert main(["views", "cross-server-links", "--evidence-dir", str(ev_dir), "--run", other_run]) == 2
    assert "run not found" in capsys.readouterr().err


def _request(port: int, method: str, path: str, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()
    finally:
        conn.close()


@contextlib.contextmanager
def _serving(runtime):
    server = ViewerServer(runtime, port=0)
    server.start()
    errors: list[BaseException] = []

    def run_client(fn):
        def target():
            try:
                fn(server.address[1])
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=target)

        async def pump():
            server.reader.attach_loop(asyncio.get_running_loop())
            worker.start()
            while worker.is_alive():
                await asyncio.sleep(0.02)

        asyncio.run(pump())
        worker.join()
        if errors:
            raise errors[0]

    try:
        yield server, run_client
    finally:
        server.stop()


def test_live_viewer_views_endpoints_are_readonly_and_return_expected_ids(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    _seed_sample_graph(runtime.graph)
    try:
        with _serving(runtime) as (_, run_client):
            def checks(port):
                status, _, body = _request(port, "GET", "/api/views")
                assert status == 200
                data = json.loads(body)
                assert [v["name"] for v in data["views"]] == list(VIEWS)

                status, _, body = _request(port, "GET", "/api/view/cross-server-links")
                assert status == 200
                view_res = json.loads(body)
                assert view_res["view"] == "cross-server-links"
                assert view_res["cypher"] == VIEWS["cross-server-links"].cypher
                assert "BUILT_FROM|ImageTag:img:abc|Commit:demo/shop@abc" in view_res["edges"]
                assert "Commit:demo/shop@abc" in view_res["nodes"]

                status, _, body = _request(port, "GET", "/api/view/unknown-view")
                assert status == 404
                err = json.loads(body)["error"]
                for name in VIEWS:
                    assert name in err

                for method in ("POST", "PUT", "DELETE"):
                    for p in ("/api/views", "/api/view/cross-server-links"):
                        st, _, _ = _request(port, method, p, body=b"{}")
                        assert st == 405

            run_client(checks)
    finally:
        runtime.close()


def _run_chrome(url: str, tmp_path: Path) -> dict:
    chunks: list[bytes] = []
    err: list[bytes] = []
    dumped = threading.Event()

    def drain_out():
        while chunk := proc.stdout.read1(1 << 16):
            chunks.append(chunk)
            if re.search(rb'<pre id="browser-result">.*?</pre>', b"".join(chunks)):
                break
        dumped.set()

    def drain_err():
        err.append(proc.stderr.read())

    readers = [threading.Thread(target=f, daemon=True) for f in (drain_out, drain_err)]
    proc = subprocess.Popen(
        [
            str(CHROME),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            f"--user-data-dir={tempfile.mkdtemp(dir=tmp_path)}",
            "--window-size=1440,950",
            "--virtual-time-budget=8000",
            "--dump-dom",
            url,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    for t in readers:
        t.start()
    complete = dumped.wait(40)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()
    for t in readers:
        t.join(timeout=5)
    stdout = b"".join(chunks).decode("utf-8", "replace")
    stderr = b"".join(err).decode("utf-8", "replace")
    assert complete, f"Chrome produced no result dump.\n{stderr}\n{stdout}"
    match = re.search(r'<pre id="browser-result">(.*?)</pre>', stdout)
    assert match, stdout
    return json.loads(html.unescape(match.group(1)))


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_static_replay_view_select_highlights_and_shows_cypher_in_browser(tmp_path):
    dev_dir = ROOT / "tests" / "data" / "replay_dev"
    site_dir = tmp_path / "site"
    with contextlib.redirect_stdout(io.StringIO()):
        assert main(["export-static", "--out", str(site_dir), "--scenarios-dir", str(dev_dir)]) == 0

    sc_data = json.loads((site_dir / "scenarios/01-bad-deploy-5xx.json").read_text(encoding="utf-8"))
    assert set(sc_data["views"]) == set(VIEWS)
    assert sc_data["views"]["cross-server-links"]["cypher"] == VIEWS["cross-server-links"].cypher
    expected_cross_nodes = sc_data["views"]["cross-server-links"]["nodes"]
    expected_cross_edges = sc_data["views"]["cross-server-links"]["edges"]
    assert expected_cross_nodes and expected_cross_edges

    api_view_hits: list[str] = []
    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          for (let i = 0; i < 60; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().active &&
                document.getElementById('view-select').dataset.ordered === '1') break;
            await wait(50);
          }
          const st = window.__kartoReplay.getState();
          window.__kartoReplay.goToFrame(st.frameCount - 1);
          await wait(200);
          const sel = document.getElementById('view-select');
          const options = [...sel.options].map(o => o.value);
          const cypherHiddenAll = document.getElementById('view-cypher').hidden;

          sel.value = 'cross-server-links';
          sel.dispatchEvent(new Event('change'));
          await wait(150);
          const graphActive = document.getElementById('graph').classList.contains('view-active');
          const matchedNodes = [...document.querySelectorAll('#graph .node.view-match')].map(n => n.getAttribute('data-node-id')).sort();
          const matchedEdges = [...document.querySelectorAll('#graph .edge.view-match')].map(e => e.getAttribute('data-edge-id')).sort();
          const dimmedNodes = document.querySelectorAll('#graph .node.view-dim').length;
          const cypherOpen = !document.getElementById('view-cypher').hidden && document.getElementById('view-cypher').open;
          const cypherText = document.getElementById('view-cypher-text').textContent;

          // what-each-call-saw brings in ToolCall nodes and OBSERVED edges automatically
          sel.value = 'what-each-call-saw';
          sel.dispatchEvent(new Event('change'));
          await wait(150);
          const toolCallNodes = [...document.querySelectorAll('#graph .node.view-match')]
            .filter(n => (n.getAttribute('data-node-id') || '').startsWith('ToolCall:')).length;
          const observedEdges = document.querySelectorAll('#graph .edge.obs.view-match').length;

          // Back to All
          sel.value = '';
          sel.dispatchEvent(new Event('change'));
          await wait(150);
          const backToAllHidden = document.getElementById('view-cypher').hidden && !document.getElementById('graph').classList.contains('view-active');

          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({
            scenarioId: st.scenarioId,
            options, cypherHiddenAll, graphActive, matchedNodes, matchedEdges,
            dimmedNodes, cypherOpen, cypherText, toolCallNodes, observedEdges, backToAllHidden
          });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({error: String(e)});
          document.body.appendChild(out);
        }
      })();
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "replay.html"
            if rel.startswith("api/view/"):
                api_view_hits.append(rel)
            target = (site_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(site_dir.resolve()):
                self.send_response(404)
                self.end_headers()
                return
            body = target.read_bytes()
            if rel == "replay.html":
                body = (
                    body.decode("utf-8")
                    .replace("</body>", f"<script>{driver}</script></body>")
                    .encode("utf-8")
                )
            ctype = "text/html; charset=utf-8" if rel.endswith(".html") else "application/json; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = _run_chrome(
            f"http://127.0.0.1:{server.server_port}/replay.html?scenario=01-bad-deploy-5xx",
            tmp_path,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in res, res
    assert res["scenarioId"] == "01-bad-deploy-5xx"
    assert res["options"] == ["", *VIEWS]
    assert res["cypherHiddenAll"] is True
    assert res["graphActive"] is True
    assert res["matchedNodes"] == expected_cross_nodes
    assert res["matchedEdges"] == expected_cross_edges
    assert res["dimmedNodes"] > 0
    assert res["cypherOpen"] is True
    assert res["cypherText"] == VIEWS["cross-server-links"].cypher
    assert res["toolCallNodes"] > 0
    assert res["observedEdges"] > 0
    assert res["backToAllHidden"] is True
    assert api_view_hits == []  # static replay never hits /api/view/


def test_cross_server_links_matches_basis_join_and_legacy_join_key():
    with SessionGraph() as graph:
        graph.upsert_node("Pod", "shop/p1")
        graph.upsert_node("ImageTag", "img:1")
        graph.upsert_node("Commit", "demo/shop@1")
        graph.upsert_node("PullRequest", "demo/shop#1")
        graph.upsert_edge(
            "Pod",
            "shop/p1",
            "ImageTag",
            "img:1",
            "RUNS_IMAGE",
            "c1",
            rule="kubernetes/pods_list:Pod-[RUNS_IMAGE]->(ImageTag)",
            basis="record",
            match="same-record",
        )
        # Legacy join edge (join_key without basis)
        graph.upsert_edge(
            "ImageTag",
            "img:1",
            "Commit",
            "demo/shop@1",
            "BUILT_FROM",
            "c2",
            {"join_key": "ImageTag.tag -> Commit.sha", "join_value": "1"},
        )
        # New PR #112 join edge (basis="join" without join_key)
        graph.upsert_edge(
            "Commit",
            "demo/shop@1",
            "PullRequest",
            "demo/shop#1",
            "MERGED_VIA",
            "c3",
            rule="Commit.pr -> PullRequest.number",
            basis="join",
            match="exact",
        )
        tool = GraphQueryTool(graph)
        res = tool(view="cross-server-links")
        assert view_ids("cross-server-links", res["rows"]) == {
            "nodes": ["Commit:demo/shop@1", "ImageTag:img:1", "PullRequest:demo/shop#1"],
            "edges": [
                "BUILT_FROM|ImageTag:img:1|Commit:demo/shop@1",
                "MERGED_VIA|Commit:demo/shop@1|PullRequest:demo/shop#1",
            ],
        }


def test_truncated_view_warns_in_cli_api_and_leaves_omitted_nodes_undimmed_in_viewer(
    tmp_path, capsys
):
    """201 isolated Pods exceed GraphQueryTool MAX_ROWS (200): API, CLI, and
    viewer must surface truncated=true and never dim omitted nodes as non-matches."""
    import relate

    # 1. Live API + GraphQueryTool on a 201-Pod Relate graph
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path / "live-ev")
    for i in range(201):
        runtime.graph.upsert_node(
            "Pod", f"shop/orphan-{i:03d}", {"name": f"orphan-{i:03d}", "namespace": "shop"}
        )

    # 2. Recorded run with a verified 201-Pod path_0001.rl for CLI coverage
    cli_root = tmp_path / "cli-ev"
    run_id = "a" * 32
    run_dir = cli_root / run_id
    run_dir.mkdir(parents=True)
    path_file = run_dir / "path_0001.rl"
    writer = relate.connect(str(path_file))
    try:
        for i in range(201):
            writer.execute(
                "MERGE (n:Pod {key: $key}) SET n.name = $name, n.namespace = 'shop'",
                {"key": f"shop/orphan-{i:03d}", "name": f"orphan-{i:03d}"},
            ).consume()
        writer.execute("MERGE (m:LedgerMeta {key: 'ledger'}) SET m.schema_version = 2").consume()
    finally:
        writer.close()
    digest = hashlib.sha256(path_file.read_bytes()).hexdigest()
    (run_dir / "answers.jsonl").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "record": "answer_path",
                "session_id": run_id,
                "found": True,
                "partial": False,
                "path_subgraph_file": "path_0001.rl",
                "path_subgraph_sha256": digest,
                "nodes": [{"type": "Pod", "key": "shop/orphan-000"}],
                "hops": [],
                "hints": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )

    # CLI plain text prints truncation warning; JSON carries truncated=True
    assert main(["views", "unlinked-records", "--evidence-dir", str(cli_root)]) == 0
    plain_out = capsys.readouterr().out
    assert "200 rows" in plain_out
    assert "partial result" in plain_out.lower() and "200" in plain_out

    assert main(["views", "unlinked-records", "--evidence-dir", str(cli_root), "--json"]) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["truncated"] is True
    assert json_out["row_count"] == 200
    assert len(json_out["nodes"]) == 200
    assert "Pod:shop/orphan-200" not in json_out["nodes"]

    # Live viewer API returns truncated=True and 200 ids
    api_result: dict = {}
    try:
        with _serving(runtime) as (_, run_client):
            def checks(port):
                st, _, body = _request(port, "GET", "/api/view/unlinked-records")
                assert st == 200
                data = json.loads(body)
                assert data["truncated"] is True
                assert data["row_count"] == 200
                assert len(data["nodes"]) == 200
                assert "Pod:shop/orphan-200" not in data["nodes"]
                api_result.update(data)

            run_client(checks)
    finally:
        runtime.close()

    # Viewer page in headless Chrome: shows "Partial: first 200 results" next to
    # the view header and in the Cypher panel, highlights the 200 returned ids,
    # and leaves Pod:shop/orphan-200 undimmed (zero .view-dim elements).
    if not CHROME.exists():
        pytest.skip("headless Chrome is not installed")

    snap = {
        "schema_version": 1,
        "session_id": run_id,
        "nodes": [
            {"labels": ["Pod"], "props": {"key": f"shop/orphan-{i:03d}", "name": f"orphan-{i:03d}"}}
            for i in range(201)
        ],
        "edges": [],
        "node_count": 201,
        "edge_count": 0,
        "truncated": False,
        "join_stats": {},
        "type_labels": {},
        "last_answer": None,
        "fix_scope": None,
    }
    page_html = (ROOT / "src/karto/viewer_page.html").read_text(encoding="utf-8")
    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          for (let i = 0; i < 60; i++) {
            if (document.querySelectorAll('#graph .node').length === 201 &&
                document.getElementById('view-select').dataset.ordered === '1') break;
            await wait(50);
          }
          const sel = document.getElementById('view-select');
          sel.value = 'unlinked-records';
          sel.dispatchEvent(new Event('change'));
          for (let i = 0; i < 60; i++) {
            if (document.querySelectorAll('#graph .node.view-match').length === 200) break;
            await wait(50);
          }
          const badge = document.getElementById('view-partial-badge');
          const summary = document.getElementById('view-cypher-summary').textContent;
          const desc = document.getElementById('view-desc').textContent;
          const orphan200 = document.querySelector('#graph .node[data-node-id="Pod:shop/orphan-200"]');
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({
            badgeHidden: badge.hidden,
            badgeText: badge.textContent,
            summary,
            desc,
            matchedCount: document.querySelectorAll('#graph .node.view-match').length,
            dimmedCount: document.querySelectorAll('#graph .node.view-dim').length,
            orphan200Present: Boolean(orphan200),
            orphan200Dimmed: Boolean(orphan200 && orphan200.classList.contains('view-dim')),
            orphan200Matched: Boolean(orphan200 && orphan200.classList.contains('view-match')),
          });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({error: String(e)});
          document.body.appendChild(out);
        }
      })();
    """
    served_page = page_html.replace("</body>", f"<script>{driver}</script></body>").encode("utf-8")
    views_payload = json.dumps({"views": list_views()}).encode("utf-8")
    snap_bytes = json.dumps(snap).encode("utf-8")
    view_bytes = json.dumps(api_result).encode("utf-8")

    class LiveTruncHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            p = self.path.split("?", 1)[0]
            if p == "/":
                body, ctype = served_page, "text/html; charset=utf-8"
            elif p == "/api/graph":
                body, ctype = snap_bytes, "application/json; charset=utf-8"
            elif p == "/api/views":
                body, ctype = views_payload, "application/json; charset=utf-8"
            elif p == "/api/view/unlinked-records":
                body, ctype = view_bytes, "application/json; charset=utf-8"
            elif p == "/api/handoff":
                body, ctype = b"{}", "application/json; charset=utf-8"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), LiveTruncHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = _run_chrome(f"http://127.0.0.1:{server.server_port}/", tmp_path)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in res, res
    assert res["badgeHidden"] is False
    assert res["badgeText"] == "Partial: first 200 results"
    assert "Partial: first 200 results" in res["summary"]
    assert "Partial: first 200 results" in res["desc"]
    assert res["matchedCount"] == 200
    assert res["dimmedCount"] == 0
    assert res["orphan200Present"] is True
    assert res["orphan200Dimmed"] is False
    assert res["orphan200Matched"] is False
