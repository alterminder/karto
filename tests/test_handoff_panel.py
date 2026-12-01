"""The demo prints the ledger and the handoff before it waits, and the viewer's
read-only Hand off panel (GET /api/handoff)."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from fastmcp import Client

import karto.handoff as handoff
from karto.config import build_runtime
from karto.demo import Demo
from karto.viewer import ViewerServer

ROOT = Path(__file__).resolve().parents[1]
ENV = {
    **os.environ,
    "FASTMCP_LOG_LEVEL": "CRITICAL",
    "FASTMCP_SHOW_SERVER_BANNER": "false",
    "FASTMCP_ENABLE_RICH_LOGGING": "false",
}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(port: int, method: str, path: str, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def _printed_config(out: str) -> dict:
    """The MCP config JSON the demo's Handoff block prints."""
    block = out[out.index("Handoff (") :]
    lines = block.split("2. open read-only", 1)[1].splitlines()[1:]
    json_lines = []
    for line in lines:
        if not line.startswith("     "):
            break
        json_lines.append(line[5:])
    return json.loads("\n".join(json_lines))


def _demo_cmd(root: Path, *extra: str) -> list[str]:
    # Background shell jobs inherit SIGINT as SIG_IGN and asyncio keeps it
    # ignored, so the child must restore the default handler before the CLI
    # runs or the teardown SIGINT never stops the demo.
    return [
        sys.executable, "-c",
        "import runpy, signal; "
        "signal.signal(signal.SIGINT, signal.default_int_handler); "
        'runpy.run_module("karto.cli", run_name="__main__")',
        "demo",
        "--config", str(ROOT / "proxy.yaml"), "--evidence-root", str(root), *extra,
    ]


def test_viewer_demo_prints_ledger_and_handoff_before_it_waits(tmp_path):
    port = _free_port()
    proc = subprocess.Popen(
        _demo_cmd(tmp_path, "--viewer-port", str(port), "--step-delay", "0"),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ENV, text=True,
    )
    lines: list[str] = []
    try:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            if not line:
                break
            lines.append(line)
            if line.startswith("Demo complete"):
                break
        out = "".join(lines)
        assert "Demo complete. The viewer keeps serving" in out, out
        # Ledger and handoff come first, then the wait.
        assert out.index("Ledger directory") < out.index("Handoff (") < out.index("Demo complete")
        assert "answers.jsonl: 5 answer_path records" in out
        assert "join_stats.jsonl: written when you quit" in out
        (directory,) = tmp_path.iterdir()
        for name in ("path_0001.rl", "path_0002.rl", "path_0003.rl", "path_0004.rl", "path_0005.rl"):
            digest = hashlib.sha256((directory / name).read_bytes()).hexdigest()
            assert f"{name}  sha256={digest}" in out

        # The panel's data matches the printed block, from the same function.
        status, _, body = _request(port, "GET", "/api/handoff")
        assert status == 200
        info = json.loads(body)
        path_file = (directory / "path_0005.rl").resolve()
        assert info["verified"] is True and info["state"] == "ok"
        assert info["path_file"] == str(path_file)
        assert info["sha256"] == hashlib.sha256(path_file.read_bytes()).hexdigest()
        assert json.loads(info["mcp_config"]) == _printed_config(out)
        assert f"1. verify: {info['verify_command']}" in out
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            rest, _ = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
    assert proc.returncode == 0, rest
    assert "DEMO OK" in rest and "Ledger directory" not in rest
    assert (directory / "join_stats.jsonl").exists()
    # The path files printed before the wait were already final.
    for name in ("path_0001.rl", "path_0002.rl", "path_0003.rl", "path_0004.rl", "path_0005.rl"):
        digest = hashlib.sha256((directory / name).read_bytes()).hexdigest()
        assert f"{name}  sha256={digest}" in out


def test_viewer_demo_with_exit_prints_ledger_and_handoff_with_same_counts(tmp_path):
    port = _free_port()
    result = subprocess.run(
        _demo_cmd(tmp_path, "--viewer-port", str(port), "--step-delay", "0", "--exit"),
        capture_output=True, env=ENV, text=True, timeout=120,
    )
    out = result.stdout
    assert result.returncode == 0, out
    assert "Demo complete" not in out
    assert out.index("Ledger directory") < out.index("Handoff (") < out.index("DEMO OK")
    assert "answers.jsonl: 5 answer_path records" in out
    assert re.search(r"join_stats\.jsonl: \d+ rules", out)
    assert "nodes=25 edges=31" in out


# -- GET /api/handoff ---------------------------------------------------------


@pytest.fixture(scope="module")
def served(tmp_path_factory):
    """The scripted demo questions on one runtime, with the viewer on it.

    /api/handoff never touches the graph, so no owner loop is needed."""
    root = tmp_path_factory.mktemp("ev") / "<script>alert(1)</script>"
    demo = Demo(ROOT / "proxy.yaml", root)
    asyncio.run(demo.scenario())
    assert not demo.failures
    server = ViewerServer(demo.runtime, port=0)
    server.start()
    try:
        yield server.address[1], demo.runtime
    finally:
        server.stop()
        demo.runtime.close()


def _handoff(port: int) -> dict:
    status, headers, body = _request(port, "GET", "/api/handoff")
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    return json.loads(body)


def test_api_handoff_verifies_the_last_path_file(served):
    port, runtime = served
    info = _handoff(port)
    path_file = Path(info["path_file"])
    assert path_file.name == info["path_file_name"] == "path_0005.rl"
    assert info["run_id"] == runtime.run_id
    assert info["verified"] is True and info["state"] == "ok"
    assert info["sha256"] == hashlib.sha256(path_file.read_bytes()).hexdigest()
    assert info["answers"] == str(path_file.parent / "answers.jsonl")
    assert json.loads(info["mcp_config"]) == handoff.mcp_config(info["answers"], path_file)
    # Paths only: no file contents, no question text.
    assert "Why is checkout failing" not in json.dumps(info)


def test_api_handoff_reports_a_one_byte_tamper_and_a_missing_file(served):
    port, _ = served
    path_file = Path(_handoff(port)["path_file"])
    original = path_file.read_bytes()
    data = bytearray(original)
    data[len(data) // 2] ^= 0x01
    try:
        path_file.write_bytes(bytes(data))
        info = _handoff(port)
        assert info["verified"] is False and info["state"] == "mismatch"
        path_file.unlink()
        info = _handoff(port)
        assert info["verified"] is False and info["state"] == "missing"
    finally:
        path_file.write_bytes(original)
    assert _handoff(port)["state"] == "ok"


def test_api_handoff_carries_a_script_path_as_data_and_the_page_uses_textcontent(served):
    port, _ = served
    info = _handoff(port)
    assert "<script>alert(1)</script>" in info["path_file"]
    _, _, page = _request(port, "GET", "/")
    text = page.decode("utf-8")
    handoff_js = text[text.index("function renderHandoff") : text.index("function tickHandoff")]
    assert "textContent" in handoff_js
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in text


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH"])
def test_api_handoff_refuses_write_methods(served, method):
    port, _ = served
    status, headers, _ = _request(port, method, "/api/handoff", body=b"{}")
    assert status == 405 and headers.get("Allow") == "GET"


def test_docker_note_carries_the_readme_export_command(served, monkeypatch):
    port, runtime = served
    monkeypatch.setattr(handoff, "in_container", lambda: False)
    assert "docker_export" not in _handoff(port)
    monkeypatch.setattr(handoff, "in_container", lambda: True)
    command = _handoff(port)["docker_export"]
    assert command == handoff.DOCKER_EXPORT.replace("<run_uuid>", runtime.run_id).replace(
        "<path_file>", "path_0005.rl"
    )
    assert command.startswith(f"RUN={runtime.run_id} ")
    assert "\nFILE=path_0005.rl " in command
    assert "karto handoff-config" in command and "mcp.json" in command
    # One source of truth: the handoff doc shows exactly this command.
    readme = (ROOT / "docs/site/handoff.md").read_text(encoding="utf-8")
    assert textwrap.indent(handoff.DOCKER_EXPORT, "   ") in readme


def test_no_found_path_means_no_handoff_data(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)
    server = ViewerServer(runtime, port=0)
    server.start()
    try:
        port = server.address[1]
        assert _handoff(port) == {}

        async def no_path():
            async with Client(runtime.proxy) as client:
                await client.call_tool(
                    "github_pull_request_read",
                    {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
                )
                result = await client.call_tool(
                    "graph_path", {"start": "PullRequest:42", "end_type": "Pod"}
                )
                return result.structured_content

        assert asyncio.run(no_path())["found"] is False
        assert runtime.ledger.last_answer is not None
        assert _handoff(port) == {}
    finally:
        server.stop()
        runtime.close()


# -- append safety ------------------------------------------------------------


def test_api_handoff_ignores_an_append_in_progress(served):
    """A poll that lands mid-append (no trailing newline yet, even a cut
    multi-byte character) still verifies against the last complete record."""
    port, _ = served
    answers = Path(_handoff(port)["answers"])
    original = answers.read_bytes()
    try:
        answers.write_bytes(original + '{"record": "answer_path", "question": "café'.encode()[:-1])
        info = _handoff(port)
        assert info["verified"] is True and info["state"] == "ok"
        assert handoff.verify_evidence(answers, info["path_file"]) == 0
        # A corrupt COMPLETE line is a real read error: 503, never a verdict.
        answers.write_bytes(original + b"{not json}\n")
        status, _, body = _request(port, "GET", "/api/handoff")
        assert status == 503 and b"handoff unavailable" in body
    finally:
        answers.write_bytes(original)
    assert _handoff(port)["state"] == "ok"


# The page's own panel functions, run in Node over a stub DOM: ok -> failed
# poll -> recovery. No browser dependency; skipped where Node is missing.
_PANEL_HARNESS = r"""
const src = require("fs").readFileSync(0, "utf8");
const els = {};
const node = (id) => els[id] || (els[id] = {
  id, hidden: false, disabled: false, textContent: "", title: "", className: "",
  attrs: {}, setAttribute(k, v) { this.attrs[k] = String(v); },
  addEventListener() {},
});
global.document = { getElementById: node };
global.navigator = {};
let replies = [];
global.fetch = () => {
  const r = replies.shift();
  return Promise.resolve({ ok: r.status === 200, status: r.status,
                           text: () => Promise.resolve(r.body) });
};
const tickHandoff = new Function(src + "\nreturn tickHandoff;")();
const ok = JSON.stringify(JSON.parse(process.env.HANDOFF_JSON));
const badge = () => ({ text: els["ho-badge"].textContent,
                       state: els["ho-badge"].attrs["data-state"],
                       cls: els["ho-badge"].className,
                       copyDisabled: els["ho-copy-config"].disabled,
                       hidden: els["handoff"].hidden });
const settle = () => new Promise((r) => setTimeout(r, 10));
(async () => {
  const seen = [];
  for (const reply of [{ status: 200, body: ok },
                       { status: 503, body: '{"error": "handoff unavailable"}' },
                       { status: 200, body: ok }]) {
    replies.push(reply);
    tickHandoff();
    await settle();
    seen.push(badge());
  }
  replies.push(null);  // fetch itself rejects (viewer gone)
  global.fetch = () => Promise.reject(new Error("network"));
  tickHandoff();
  await settle();
  seen.push(badge());
  console.log(JSON.stringify(seen));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_page_never_keeps_a_green_badge_after_a_failed_poll(served):
    port, _ = served
    page = (ROOT / "src/karto/viewer_page.html").read_text()
    panel = page[page.index("// -- Hand off panel") : page.index("var lastSnap = null;")]
    _, _, body = _request(port, "GET", "/api/handoff")
    result = subprocess.run(
        ["node", "-e", _PANEL_HARNESS],
        input=panel, capture_output=True, text=True, timeout=30,
        env={**os.environ, "HANDOFF_JSON": body.decode()},
    )
    assert result.returncode == 0, result.stderr
    ok, failed, recovered, unreachable = json.loads(result.stdout)
    assert ok["state"] == "ok" and ok["cls"] == "badge found" and not ok["copyDisabled"]
    for neutral in (failed, unreachable):
        assert neutral["state"] == "unknown" and neutral["text"] == "checking…"
        assert neutral["cls"] == "badge" and "verified" not in neutral["text"]
        assert neutral["copyDisabled"] is True
    # The same body as before the failure re-renders: green and usable again.
    assert recovered == ok
