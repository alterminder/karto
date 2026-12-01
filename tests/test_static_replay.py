"""Static replay export (`karto export-static`) and viewer static mode."""

from __future__ import annotations

import contextlib
import html
import io
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

# websockets arrives transitively via fastmcp-slim; keep it out of pyproject.
try:
    from websockets.sync.client import connect as ws_connect
except ImportError:
    ws_connect = None

from karto.cli import main
from karto.demo import _INTERNAL_HOST, _TOKEN_SIGNATURE, assert_export_safe
from karto.site_v3 import THEME_BOOT_JS, THEME_SWITCH_HTML
from test_homelab_replay import assert_capture_safe

ROOT = Path(__file__).resolve().parents[1]
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


@pytest.fixture(scope="module")
def exported_sites(tmp_path_factory):
    """Build both synthetic and homelab static exports once for the module."""
    syn_dir = tmp_path_factory.mktemp("static-synthetic") / "site"
    hl_dir = tmp_path_factory.mktemp("static-homelab") / "site"
    syn_out, hl_out = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(syn_out):
        syn_code = main(["export-static", "--out", str(syn_dir)])
    with contextlib.redirect_stdout(hl_out):
        hl_code = main(
            ["export-static", "--scenario", "homelab", "--out", str(hl_dir)]
        )
    assert syn_code == 0, syn_out.getvalue()
    assert hl_code == 0, hl_out.getvalue()
    return {
        "synthetic": (syn_dir, syn_out.getvalue()),
        "homelab": (hl_dir, hl_out.getvalue()),
    }


def test_export_static_produces_expected_files_and_counts(exported_sites):
    syn_dir, syn_stdout = exported_sites["synthetic"]
    assert "DEMO OK" in syn_stdout and "[FAIL]" not in syn_stdout
    assert "Static replay exported" in syn_stdout

    for rel in (
        "index.html",
        "scenarios.html",
        "try.html",
        "replay.html",
        "replay.js",
        "assets/favicon.svg",
        "assets/hero-light.png",
        "assets/hero-dark.png",
        "assets/how-it-works.svg",
        "assets/kagent-fix-architecture.svg",
        "assets/fonts/instrument-sans-latin.woff2",
        "assets/fonts/geist-mono-latin.woff2",
        "assets/fonts/OFL-InstrumentSans.txt",
        "assets/fonts/OFL-Geist.txt",
        "docs/index.html",
        "docs/how-it-works.html",
        "docs/where-karto-fits.html",
        "docs/what-is-kept.html",
        "docs/handoff.html",
        "docs/integrations.html",
        "docs/tools.html",
        "docs/mappings.html",
        "docs/read-only-policy.html",
        "docs/evaluation.html",
        "graph.json",
        "api/graph",
        "steps/step_1.json",
        "steps/step_2.json",
        "steps/step_3.json",
        "answers.json",
        "join_stats.json",
        "incidents.json",
        "api/incidents",
        "connections.json",
        "api/connections",
        "handoff.json",
        "api/handoff",
        *(f"paths/path_000{i}.json" for i in range(1, 6)),
    ):
        assert (syn_dir / rel).is_file(), f"missing {rel}"

    step1 = json.loads((syn_dir / "steps/step_1.json").read_text())
    step2 = json.loads((syn_dir / "steps/step_2.json").read_text())
    step3 = json.loads((syn_dir / "steps/step_3.json").read_text())
    graph = json.loads((syn_dir / "graph.json").read_text())

    assert step1["static"] is True and step1["step"] == 1 and step1["step_count"] == 3
    assert (step1["node_count"], step1["edge_count"]) == (20, 25)
    assert step1["question"] == "Is pull request #42 live, and where?"
    assert [n["type"] for n in step1["last_answer"]["nodes"]] == [
        "PullRequest",
        "Commit",
        "ImageTag",
        "Pod",
    ]
    assert step1["handoff"]["path_file_name"] == "path_0003.rl"
    assert step1["handoff"]["path_file"] == "paths/path_0003.json"
    assert step1["handoff"]["verified"] is True
    assert "verify_command" not in step1["handoff"]
    assert "mcp_config" not in step1["handoff"]

    assert step2["static"] is True and step2["step"] == 2
    assert (step2["node_count"], step2["edge_count"]) == (22, 27)
    assert step2["question"] == "Why is checkout failing?"
    assert [n["type"] for n in step2["last_answer"]["nodes"]] == [
        "Alert",
        "Pod",
        "ImageTag",
        "Commit",
        "PullRequest",
    ]
    assert step2["handoff"]["path_file_name"] == "path_0004.rl"

    assert step3["static"] is True and step3["step"] == 3
    assert (step3["node_count"], step3["edge_count"]) == (25, 31)
    assert step3["question"] == "Why does payments keep restarting?"
    assert [n["type"] for n in step3["last_answer"]["nodes"]] == [
        "Event",
        "Pod",
        "ImageTag",
    ]
    assert step3["handoff"]["path_file_name"] == "path_0005.rl"
    assert graph == step3

    answers = json.loads((syn_dir / "answers.json").read_text())
    assert answers["static"] is True and answers["answer_count"] == 5
    assert sum(a["found"] for a in answers["answers"]) == 3
    assert sum(a["partial"] for a in answers["answers"]) == 2

    join_stats = json.loads((syn_dir / "join_stats.json").read_text())
    assert join_stats["static"] is True
    assert sum(r["matched"] for r in join_stats["rules"]) == 5
    assert len(join_stats["rules"]) >= 7

    incidents = json.loads((syn_dir / "incidents.json").read_text())
    assert incidents["static"] is True and len(incidents["incidents"]) == 1
    run_id = incidents["incidents"][0]["run_id"]
    assert incidents["incidents"][0]["answer_count"] == 5
    assert incidents["incidents"][0]["path_count"] == 5

    detail = json.loads((syn_dir / "incidents" / f"{run_id}.json").read_text())
    assert detail["static"] is True and len(detail["answers"]) == 5
    assert all(a["verification"] == "verified" and a["snapshot"] for a in detail["answers"])

    connections = json.loads((syn_dir / "connections.json").read_text())
    assert connections["static"] is True
    assert connections["editable"] is False and connections["mode"] == "static"
    assert {"github", "grafana", "kubernetes"} <= {
        t["name"] for t in connections["tiles"]
    }

    # Homelab scenario check
    hl_dir, hl_stdout = exported_sites["homelab"]
    assert "DEMO OK" in hl_stdout and "[FAIL]" not in hl_stdout
    hl_graph = json.loads((hl_dir / "graph.json").read_text())
    assert hl_graph["static"] is True and hl_graph["scenario"] == "homelab"
    assert (hl_graph["node_count"], hl_graph["edge_count"]) == (41, 46)
    hl_answers = json.loads((hl_dir / "answers.json").read_text())
    assert hl_answers["answer_count"] == 7
    assert len(list((hl_dir / "paths").glob("path_*.json"))) == 7


@pytest.mark.parametrize("scenario", ["synthetic", "homelab"])
def test_export_static_has_no_absolute_urls_or_external_hosts_and_passes_privacy_scan(
    exported_sites, scenario
):
    site_dir, _ = exported_sites[scenario]
    files = [f for f in site_dir.rglob("*") if f.is_file()]
    assert files

    for file in files:
        rel = file.relative_to(site_dir)
        # Binary frozen Relate stores, fonts, and site screenshot assets: scan raw
        # bytes for credentials, internal hostnames, and leaked host paths.
        if file.suffix in (".rl", ".png", ".woff2"):
            raw_latin1 = file.read_bytes().decode("latin1")
            assert not _TOKEN_SIGNATURE.search(raw_latin1), f"credential in {rel}"
            for match in _INTERNAL_HOST.finditer(raw_latin1):
                assert match.group().lower() == "registry.alter.lab", (
                    f"internal host {match.group()!r} in {rel}"
                )
            for forbidden in (str(site_dir), str(ROOT), "/Users/", "/home/", "/var/folders/"):
                assert forbidden not in raw_latin1, f"host path {forbidden!r} leaked in {rel}"
            continue

        raw = file.read_text(encoding="utf-8")

        # Bundled OFL font licenses: verify no credentials, internal hosts, or host paths.
        if rel.parent == Path("assets/fonts") and file.name.startswith("OFL-"):
            assert not _TOKEN_SIGNATURE.search(raw), f"credential in {rel}"
            for match in _INTERNAL_HOST.finditer(raw):
                assert match.group().lower() == "registry.alter.lab", (
                    f"internal host {match.group()!r} in {rel}"
                )
            for forbidden in (str(site_dir), str(ROOT), "/Users/", "/home/", "/var/folders/"):
                assert forbidden not in raw, f"host path {forbidden!r} leaked in {rel}"
            continue

        # Shared third-party neo4j-viz viewer runtime (extracted from the
        # installed wheel): contains minified JS regexes, XML namespace URIs,
        # and embedded base64 fonts/icons, so verify it carries no credentials,
        # external resource loads, internal hosts, or host filesystem paths.
        if file.name in ("relate-viewer.js", "relate-viewer.css"):
            assert not _TOKEN_SIGNATURE.search(raw), f"credential in {rel}"
            for match in _INTERNAL_HOST.finditer(raw):
                assert match.group().lower() == "registry.alter.lab", (
                    f"internal host {match.group()!r} in {rel}"
                )
            assert not re.search(r"url\(\s*[\"']?https?://", raw, re.IGNORECASE), (
                f"external CSS url() in {rel}"
            )
            assert not re.search(
                r"(?:src|href)\s*=\s*[\"'](?:https?:|/|//)", raw, re.IGNORECASE
            ), f"non-relative src/href in {rel}"
            assert "@import" not in raw and "fonts.googleapis" not in raw
            for forbidden in (str(site_dir), str(ROOT), "/Users/", "/home/", "/var/folders/"):
                assert forbidden not in raw, f"host path {forbidden!r} leaked in {rel}"
            continue

        # GPL-3.0 license and third-party notice accompanying the optional
        # neo4j-viz viewer runtime: verify no host paths, credentials, internal
        # hosts, or external resource directives.
        if file.parent.name == "relate-viewer" and file.name in ("LICENSE", "THIRD_PARTY.md"):
            if file.name == "THIRD_PARTY.md":
                assert not _TOKEN_SIGNATURE.search(raw), f"credential in {rel}"
            for match in _INTERNAL_HOST.finditer(raw):
                assert match.group().lower() == "registry.alter.lab", (
                    f"internal host {match.group()!r} in {rel}"
                )
            assert not re.search(
                r"(?:src|href)\s*=\s*[\"'](?:https?:|/|//)", raw, re.IGNORECASE
            ), f"non-relative src/href in {rel}"
            assert "@import" not in raw and "fonts.googleapis" not in raw
            for forbidden in (str(site_dir), str(ROOT), "/Users/", "/home/", "/var/folders/"):
                assert forbidden not in raw, f"host path {forbidden!r} leaked in {rel}"
            continue

        # 1. Privacy scan over both raw text and parsed JSON (when applicable).
        privacy_raw = raw
        if file.suffix == ".svg":
            assert not _TOKEN_SIGNATURE.search(raw), f"credential in {rel}"
            privacy_raw = re.sub(
                r"data:image/(?:png|svg\+xml);base64,[A-Za-z0-9+/=]+",
                "data:image/inline",
                raw,
            )
        assert_capture_safe(privacy_raw)
        assert_export_safe(privacy_raw)
        if file.suffix == ".json" or file.parent.name == "api":
            parsed = json.loads(raw)
            assert_capture_safe(parsed)
            assert_export_safe(parsed)

        # 2. No external hosts, CDNs, fonts, or http(s):// URLs anywhere.
        # Allowed: the outbound GitHub repository links on the site pages
        # (header, footer, try-it doc links, landing architecture link) and
        # the loopback instruction URLs in the try-it path picker.
        scan_raw = raw
        docs_pages = {
            Path("docs/index.html"),
            Path("docs/how-it-works.html"),
            Path("docs/where-karto-fits.html"),
            Path("docs/what-is-kept.html"),
            Path("docs/handoff.html"),
            Path("docs/integrations.html"),
            Path("docs/tools.html"),
            Path("docs/mappings.html"),
            Path("docs/read-only-policy.html"),
            Path("docs/evaluation.html"),
        }
        site_pages = {
            Path("index.html"),
            Path("scenarios.html"),
            Path("try.html"),
            Path("replay.html"),
            *docs_pages,
        }
        if rel in site_pages or file.suffix == ".svg":
            scan_raw = scan_raw.replace("http://www.w3.org/2000/svg", "")
        if rel in site_pages:
            scan_raw = scan_raw.replace(
                "https://github.com/alterminder/karto", ""
            )
            if rel == Path("index.html"):
                scan_raw = scan_raw.replace("https://relatedb.ai", "")
            assert not re.search(
                r'<(?:script|link|img)[^>]+(?:src|href)\s*=\s*["\'](?:https?:|/|//)',
                raw,
                re.IGNORECASE,
            ), f"external asset in {rel}"
            assert not re.search(r"url\(\s*[\"']?https?://", raw, re.IGNORECASE), (
                f"external CSS url() in {rel}"
            )
        if rel in {Path("index.html"), Path("try.html"), Path("docs/index.html")}:
            scan_raw = re.sub(
                r"http://127\.0\.0\.1(?::[0-9]+)?(?:/[^\s\"'`<>]*)?", "", scan_raw
            )
        assert not re.search(r"https?://", scan_raw, re.IGNORECASE), (
            f"external or absolute URL in {rel}"
        )
        assert not re.search(r"(?:src|href)\s*=\s*[\"'](?:/|//)", raw, re.IGNORECASE), (
            f"non-relative src/href in {rel}"
        )
        assert "@import" not in raw and "fonts.googleapis" not in raw

        # 3. No leaked host filesystem paths.
        for forbidden in (str(site_dir), str(ROOT), "/Users/", "/home/", "/var/folders/"):
            assert forbidden not in raw, (
                f"host path {forbidden!r} leaked in {rel}"
            )

    page = (site_dir / "replay.html").read_text(encoding="utf-8")
    assert not re.search(r"fetch\(\s*[\"']/", page), "root-relative fetch path in replay.html"


def _run_chrome_narrow(
    url: str, driver_js: str, tmp_path: Path, inject_into: Path | None, width: int
) -> dict:
    """Headless Chrome clamps --window-size to >=500 CSS px, so narrow viewports
    are driven over CDP with a device metrics override; the driver's
    #browser-result pre is read via Runtime.evaluate. Every network step has a
    finite timeout and Chrome is killed and reaped in finally."""
    import urllib.request

    if inject_into is not None:
        original = inject_into.read_text(encoding="utf-8")
        inject_into.write_text(
            original.replace("</body>", f"<script>{driver_js}</script></body>"),
            encoding="utf-8",
        )
    else:
        original = None
    profile = tempfile.mkdtemp(dir=tmp_path)
    proc = None
    try:
        proc = subprocess.Popen(
            [
                str(CHROME),
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--hide-scrollbars",
                f"--user-data-dir={profile}",
                "--remote-debugging-port=0",
                "about:blank",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        port = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            port_file = Path(profile) / "DevToolsActivePort"
            if port_file.exists():
                port = int(port_file.read_text().splitlines()[0])
                break
            time.sleep(0.1)
        assert port, "Chrome did not open a debug port"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as resp:
            targets = json.load(resp)
        ws_url = next(t["webSocketDebuggerUrl"] for t in targets if t["type"] == "page")
        with ws_connect(ws_url, open_timeout=5, close_timeout=5, max_size=8 << 20) as ws:
            mid = 0

            def send(method, params):
                nonlocal mid
                mid += 1
                ws.send(json.dumps({"id": mid, "method": method, "params": params}))
                return mid

            def recv(want_id=None, event=None, timeout=40):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    msg = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
                    if want_id is not None and msg.get("id") == want_id:
                        return msg
                    if event is not None and msg.get("method") == event:
                        return msg
                raise AssertionError(f"CDP timeout waiting for id={want_id} event={event}")

            send("Emulation.setDeviceMetricsOverride", {
                "width": width, "height": 950, "deviceScaleFactor": 1, "mobile": False,
            })
            send("Page.enable", {})
            recv(want_id=send("Page.navigate", {"url": url}))
            recv(event="Page.loadEventFired")
            value = None
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                rid = send("Runtime.evaluate", {
                    "expression": "(() => { const n = document.getElementById('browser-result'); return n ? n.textContent : null; })()",
                    "returnByValue": True,
                })
                try:
                    value = recv(want_id=rid, timeout=5).get("result", {}).get("result", {}).get("value")
                except TimeoutError:
                    continue  # one slow round-trip must not kill the poll loop
                if value:
                    break
                time.sleep(0.2)
            assert value, "Chrome produced no browser-result over CDP"
            return json.loads(value)
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
        if inject_into is not None and original is not None:
            inject_into.write_text(original, encoding="utf-8")


def _run_chrome(
    url: str,
    driver_js: str,
    tmp_path: Path,
    *,
    inject_into: Path | None = None,
    width: int = 1440,
    use_cdp: bool = False,
) -> dict:
    if width < 500 or use_cdp:
        return _run_chrome_narrow(url, driver_js, tmp_path, inject_into, width)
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

    if inject_into is not None:
        original = inject_into.read_text(encoding="utf-8")
        inject_into.write_text(
            original.replace("</body>", f"<script>{driver_js}</script></body>"),
            encoding="utf-8",
        )
    else:
        original = None

    readers = [threading.Thread(target=f, daemon=True) for f in (drain_out, drain_err)]
    try:
        proc = subprocess.Popen(
            [
                str(CHROME),
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                f"--user-data-dir={tempfile.mkdtemp(dir=tmp_path)}",
                f"--window-size={width},950",
                "--virtual-time-budget=7000",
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
    finally:
        if inject_into is not None and original is not None:
            inject_into.write_text(original, encoding="utf-8")

    stdout = b"".join(chunks).decode("utf-8", "replace")
    stderr = b"".join(err).decode("utf-8", "replace")
    assert complete, f"Chrome produced no result dump.\n{stderr}\n{stdout}"
    match = re.search(r'<pre id="browser-result">(.*?)</pre>', stdout)
    assert match, stdout
    return json.loads(html.unescape(match.group(1)))


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_static_replay_in_browser_from_subfolder_and_file_url_steps_and_disables_writes(
    exported_sites, tmp_path
):
    syn_dir, _ = exported_sites["synthetic"]
    posts: list[str] = []
    root_escapes: list[str] = []
    prefix = "/sub/folder/"

    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          await wait(500);
          // If recorded scenarios are bundled (e.g. replay/scenarios/), switch to
          // the scripted demo option so this test exercises the 3-step controls.
          const scenSel = document.getElementById('scenario-select');
          if (scenSel && !document.getElementById('replay-bar').hidden) {
            scenSel.value = '__scripted__';
            scenSel.dispatchEvent(new Event('change'));
            await wait(350);
          }
          const cards = () => [...document.querySelectorAll('#session-view #graph .node')];
          const step3Keys = cards().map(n => n.dataset.key);
          const step3Nodes = document.getElementById('n-nodes').textContent;

          document.querySelector('#step-controls [data-step="1"]').click();
          await wait(350);
          const step1Keys = cards().map(n => n.dataset.key);
          const step1Nodes = document.getElementById('n-nodes').textContent;
          const step1Pressed = document.querySelector('#step-controls [data-step="1"]').getAttribute('aria-pressed');
          const step1Handoff = document.getElementById('ho-name').textContent;

          document.querySelector('#step-controls [data-step="2"]').click();
          await wait(350);
          const step2Keys = cards().map(n => n.dataset.key);
          const step2Nodes = document.getElementById('n-nodes').textContent;
          const step2Handoff = document.getElementById('ho-name').textContent;
          const handoffBtns = [...document.querySelectorAll('#handoff button')];
          const handoffCopyDisabled = handoffBtns.length > 0 && handoffBtns.every(b => b.disabled);
          const handoffConfigText = document.getElementById('ho-config').textContent;
          const handoffStaticNote = document.getElementById('ho-static-note') && !document.getElementById('ho-static-note').hidden
            ? document.getElementById('ho-static-note').textContent : '';

          // Incidents tab
          document.getElementById('tab-incidents').click();
          await wait(400);
          const incidentRuns = document.querySelectorAll('#incident-list button').length;
          const incidentTiming = document.querySelector('#incident-list button .run-timing').textContent;
          document.querySelector('#incident-list button').click();
          await wait(400);
          const incidentAnswers = document.querySelectorAll('#incident-answers button').length;
          document.querySelectorAll('#incident-answers button')[3].click();
          await wait(250);
          const incidentLaneKeys = [...document.querySelectorAll('#incidents-view #graph .node')].map(n => n.dataset.key);

          // Connections tab: every write control disabled with a note
          document.getElementById('tab-connections').click();
          await wait(400);
          const connControls = [...document.querySelectorAll('#connections-view input, #connections-view select, #connections-view button')];
          const allDisabled = connControls.length > 0 && connControls.every(c => c.disabled);
          const applyDisabled = document.getElementById('apply-btn').disabled;
          const newSessionDisabled = document.getElementById('new-session-btn').disabled;
          const draftApproveBtns = [...document.querySelectorAll('#connections-view .draft-approve')];
          const draftApproveDisabled = draftApproveBtns.length > 0 && draftApproveBtns.every(b => b.disabled);
          const connNote = document.getElementById('conn-note').hidden ? '' : document.getElementById('conn-note').textContent;

          const result = {
            bannerRemoved: document.getElementById('static-banner') === null,
            demoPillVisible: !document.getElementById('demo-replay-pill').hidden,
            demoPillText: document.getElementById('demo-replay-pill').textContent,
            statusText: document.getElementById('status').textContent,
            step1Nodes, step1Keys, step1Pressed, step1Handoff,
            step2Nodes, step2Keys, step2Handoff,
            handoffCopyDisabled, handoffConfigText, handoffStaticNote,
            step3Nodes, step3Keys,
            incidentRuns, incidentAnswers, incidentLaneKeys, incidentTiming,
            allDisabled, applyDisabled, newSessionDisabled, draftApproveDisabled, connNote,
          };
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify(result);
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({error: String(e)});
          document.body.appendChild(out);
        }
      })();
    """

    class SubfolderHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if not self.path.startswith(prefix):
                root_escapes.append(self.path)
                self.send_response(404)
                self.end_headers()
                return
            rel = self.path[len(prefix) :].split("?", 1)[0] or "replay.html"
            target = (syn_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(syn_dir.resolve()):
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
            ctype = (
                "text/html; charset=utf-8"
                if rel.endswith(".html")
                else "application/json; charset=utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            posts.append(self.path)
            self.send_response(405)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SubfolderHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = _run_chrome(
            f"http://127.0.0.1:{server.server_port}{prefix}replay.html",
            driver,
            tmp_path,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in res, res
    assert res["bannerRemoved"] is True
    assert res["demoPillVisible"] is True and res["demoPillText"] == "demo replay"
    assert "static replay" in res["statusText"]
    assert res["step1Nodes"] == "20" and res["step1Pressed"] == "true"
    assert res["step1Keys"][0] == "demo/shop#42" and res["step1Keys"][-1] == "shop/checkout-7f9c"
    assert res["step1Handoff"] == "path_0003.rl"
    assert res["step2Nodes"] == "22"
    assert (
        res["step2Keys"][0] == "CheckoutHigh5xx/shop/checkout-7f9c"
        and res["step2Keys"][-1] == "demo/shop#42"
    )
    assert res["step2Handoff"] == "path_0004.rl"
    assert res["handoffCopyDisabled"] is True
    assert res["handoffConfigText"] == ""
    assert "disabled" in res["handoffStaticNote"].lower()
    assert res["step3Nodes"] == "25"
    assert res["step3Keys"][0] == "shop/payments-9a1b/BackOff"
    assert res["incidentRuns"] == 1 and res["incidentAnswers"] == 5
    assert "Timing unavailable (static replay)" in res["incidentTiming"]
    assert "tokens (estimate, bytes/4)" in res["incidentTiming"]
    assert res["incidentLaneKeys"][0] == "CheckoutHigh5xx/shop/checkout-7f9c"
    assert res["allDisabled"] is True
    assert res["applyDisabled"] is True
    assert res["newSessionDisabled"] is True
    assert res["draftApproveDisabled"] is True
    assert "disabled" in res["connNote"].lower() and "static replay" in res["connNote"].lower()
    assert posts == []
    assert [p for p in root_escapes if p != "/favicon.ico"] == []

    # Also verify opening directly via file:// URL (using replay.js fallback in Chrome).
    file_copy = tmp_path / "file-site"
    import shutil

    shutil.copytree(syn_dir, file_copy)
    # Add a pending draft to one tile in connections.json to verify draft approve/discard buttons are disabled too.
    conn_data = json.loads((file_copy / "connections.json").read_text(encoding="utf-8"))
    conn_data["editable"] = True  # even if editable were true, static: true forces read-only
    conn_data["tiles"][0]["drafts"] = [
        {
            "id": "github-1.yaml",
            "sha256": "a" * 64,
            "yaml": "server: github\ntools: {}\n",
            "diff": "+tools: {}",
            "validation": {"ok": True, "message": "valid"},
            "dry_run": {"nodes": 1, "join_edges": 0, "node_types": {"Commit": 1}, "note": "dry run"},
        }
    ]
    for target_rel in ("connections.json", "api/connections"):
        (file_copy / target_rel).write_text(json.dumps(conn_data), encoding="utf-8")
    bundle = json.loads(
        (file_copy / "replay.js")
        .read_text(encoding="utf-8")
        .removeprefix("window.__KARTO_STATIC__ = ")
        .rstrip(";\n")
    )
    bundle["connections.json"] = conn_data
    bundle["api/connections"] = conn_data
    (file_copy / "replay.js").write_text(
        "window.__KARTO_STATIC__ = " + json.dumps(bundle) + ";\n",
        encoding="utf-8",
    )

    file_res = _run_chrome(
        (file_copy / "replay.html").as_uri(),
        driver,
        tmp_path,
        inject_into=file_copy / "replay.html",
    )
    assert "error" not in file_res, file_res
    assert file_res["bannerRemoved"] is True
    assert file_res["demoPillVisible"] is True and file_res["demoPillText"] == "demo replay"
    assert file_res["step1Nodes"] == "20" and file_res["step2Nodes"] == "22"
    assert file_res["handoffCopyDisabled"] is True
    assert file_res["handoffConfigText"] == ""
    assert "disabled" in file_res["handoffStaticNote"].lower()
    assert file_res["incidentRuns"] == 1 and file_res["allDisabled"] is True
    assert file_res["draftApproveDisabled"] is True


def test_export_static_is_deterministic_and_cleans_reused_output_dir(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    with contextlib.redirect_stdout(io.StringIO()):
        assert main(["export-static", "--out", str(first)]) == 0
        assert main(["export-static", "--out", str(second)]) == 0

    def tree(root: Path) -> dict[str, bytes]:
        return {
            str(p.relative_to(root)): p.read_bytes()
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    first_tree = tree(first)
    second_tree = tree(second)
    assert first_tree.keys() == second_tree.keys()
    mismatched = [k for k in first_tree if first_tree[k] != second_tree[k]]
    assert mismatched == [], f"non-deterministic files: {mismatched}"

    # Reusing an output directory removes stale incident/path files from earlier exports.
    stale_inc = second / "incidents" / ("0" * 32 + ".json")
    stale_path = second / "paths" / "path_9999.json"
    stale_inc.write_text("{}", encoding="utf-8")
    stale_path.write_text("{}", encoding="utf-8")
    with contextlib.redirect_stdout(io.StringIO()):
        assert main(["export-static", "--out", str(second)]) == 0
    assert tree(second) == first_tree


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_connections_startup_delay_keeps_write_controls_disabled_and_never_posts(
    exported_sites, tmp_path
):
    import time

    syn_dir, _ = exported_sites["synthetic"]
    posts: list[str] = []

    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      window.confirm = () => true;
      (async () => {
        try {
          const applyBtn = document.getElementById('apply-btn');
          const newSessionBtn = document.getElementById('new-session-btn');
          // Synchronously at startup, before the delayed metadata request can
          // answer: controls must be disabled and clicks must not POST. Both
          // are force-enabled first so only the handler/act() guards stand
          // between click and POST.
          const disabledAtStart = applyBtn.disabled && newSessionBtn.disabled;
          applyBtn.disabled = false;
          newSessionBtn.disabled = false;
          applyBtn.click();
          newSessionBtn.click();
          await wait(1500);
          // After the delayed projection loads, render() must re-disable both.
          const disabledAfterLoad = applyBtn.disabled && newSessionBtn.disabled;
          // Click again with the disabled attribute bypassed: static mode must
          // still refuse.
          applyBtn.disabled = false;
          newSessionBtn.disabled = false;
          applyBtn.click();
          newSessionBtn.click();
          await wait(100);
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ disabledAtStart, disabledAfterLoad });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) });
          document.body.appendChild(out);
        }
      })();
    """

    class DelayedHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "replay.html"
            if rel != "replay.html":
                time.sleep(1.2)
            target = (syn_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(syn_dir.resolve()):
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
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "text/html; charset=utf-8"
                if rel.endswith(".html")
                else "application/json; charset=utf-8",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            posts.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), DelayedHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = _run_chrome(
            f"http://127.0.0.1:{server.server_port}/replay.html#connections",
            driver,
            tmp_path,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in res, res
    assert res["disabledAtStart"] is True
    assert res["disabledAfterLoad"] is True
    assert posts == []


def test_workflow_and_readme_document_static_replay():
    import yaml

    workflow_path = ROOT / ".github/workflows/static-replay.yml"
    assert workflow_path.is_file()
    raw = workflow_path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw)
    triggers = parsed.get("on") or parsed.get(True)
    assert "main" in triggers["push"]["branches"]
    steps = parsed["jobs"]["build"]["steps"]
    uses = [s.get("uses") for s in steps if s.get("uses")]
    assert uses == [
        "actions/checkout@v7.0.1",
        "astral-sh/setup-uv@v10.3.3",
        "actions/upload-artifact@v7.0.2",
    ]
    assert any("karto export-static" in (s.get("run") or "") for s in steps)
    assert "upload-pages-artifact@v5.0.0" in raw

    quickstart = (ROOT / "docs/site/quickstart.md").read_text(encoding="utf-8")
    assert "### Open the static replay" in quickstart
    assert "karto export-static --out" in quickstart
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "docs/assets/replay-hero-01-1440-light.png" in readme
    assert (ROOT / "docs/assets/replay-hero-01-1440-light.png").is_file()


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_static_replay_player_plays_dev_scenario_to_final_frame_and_shows_digest(
    tmp_path,
):
    dev_dir = ROOT / "tests" / "data" / "replay_dev"
    ans_records = [
        json.loads(line)
        for line in (dev_dir / "01-bad-deploy-5xx" / "evidence" / "answers.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    expected_digest = ans_records[-1]["path_subgraph_sha256"]
    assert expected_digest

    site_dir = tmp_path / "site"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main(
            [
                "export-static",
                "--out",
                str(site_dir),
                "--scenarios-dir",
                str(dev_dir),
            ]
        )
    assert rc == 0, buf.getvalue()
    assert "1 recorded scenarios" in buf.getvalue()

    # Export safety + no external URLs / host paths on scenario outputs too.
    for rel in ("scenarios/index.json", "scenarios/01-bad-deploy-5xx.json", "replay.js"):
        raw = (site_dir / rel).read_text(encoding="utf-8")
        assert_capture_safe(raw)
        assert_export_safe(raw)
        assert not re.search(r"https?://", raw, re.IGNORECASE), f"URL in {rel}"
        for forbidden in (str(site_dir), str(ROOT), "/Users/", "/home/", "/var/folders/"):
            assert forbidden not in raw, f"host path {forbidden!r} in {rel}"

    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          for (let i = 0; i < 60; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().active) break;
            await wait(50);
          }
          const st0 = window.__kartoReplay.getState();
          const replayVisible = !document.getElementById('replay-bar').hidden;
          const question = document.getElementById('rp-question').textContent;
          const options = [...document.querySelectorAll('#scenario-select option')].map(o => o.value);
          const frame0Nodes = document.querySelectorAll('#session-view #graph .node').length;
          const pos0 = window.__kartoReplay.getNodePositions();
          const proseHiddenEarly = document.getElementById('rp-prose').hidden;

          // Step forward once and check nodes stay at exact same positions (stable layout).
          document.getElementById('rp-next').click();
          await wait(120);
          const frame1Idx = window.__kartoReplay.getState().frameIdx;
          const pos1 = window.__kartoReplay.getNodePositions();
          let maxShift = 0;
          for (const k of Object.keys(pos0)) {
            if (k in pos1) {
              maxShift = Math.max(maxShift, Math.hypot(pos1[k].x - pos0[k].x, pos1[k].y - pos0[k].y));
            }
          }

          // Play at 4x fixed pacing to the final frame.
          document.getElementById('rp-pacing').value = 'fixed';
          document.getElementById('rp-pacing').dispatchEvent(new Event('change'));
          document.getElementById('rp-speed').value = '4';
          document.getElementById('rp-speed').dispatchEvent(new Event('change'));
          document.getElementById('rp-play').click();
          for (let i = 0; i < 120; i++) {
            const st = window.__kartoReplay.getState();
            if (st.frameIdx === st.frameCount - 1 && !st.playing) break;
            await wait(80);
          }
          await wait(150);

          const stEnd = window.__kartoReplay.getState();
          const finalNodes = [...document.querySelectorAll('#session-view #graph .node')];
          const finalEdges = [...document.querySelectorAll('#session-view #graph .edge')];
          const allNodesHaveSource = finalNodes.length > 0 && finalNodes.every(n => (n.getAttribute('data-source-call') || '').length > 0);
          const allEdgesHaveSource = finalEdges.length > 0 && finalEdges.every(e => (e.getAttribute('data-source-call') || '').length > 0);

          // Focus shows the source-call tooltip; click/tap pins it until dismissed.
          finalNodes[0].focus();
          const tipText = document.getElementById('tip').textContent;
          const r0 = finalNodes[0].getBoundingClientRect();
          finalNodes[0].dispatchEvent(new MouseEvent('click', {bubbles: true, clientX: r0.left + r0.width / 2, clientY: r0.top + r0.height / 2}));
          finalNodes[0].dispatchEvent(new PointerEvent('pointerleave'));
          const tipPinnedAfterLeave = document.getElementById('tip').style.display === 'block';
          finalNodes[0].dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
          const tipHiddenAfterEscape = document.getElementById('tip').style.display === 'none';
          const inspectorGone = !document.getElementById('rp-inspector');
          const answerBody = document.getElementById('answer-body');
          const slimPanel = {
            heading: document.querySelector('aside h2').textContent,
            noChips: !answerBody.querySelector('.path-chips'),
            noEvidence: !answerBody.textContent.includes('evidence:'),
            noQuestion: !answerBody.querySelector('.q'),
            noSummary: !answerBody.querySelector('.summary'),
            bodyHidden: answerBody.hidden,
            caveat: answerBody.textContent.includes('linked, not a cause'),
          };

          const finalMetaRemoved = document.getElementById('rp-verdict-bar') === null
            && document.getElementById('rp-final-meta') === null;
          const relateShaText = document.getElementById('relate-sha').textContent;
          const answerBadgeText = document.getElementById('answer-badges').textContent;
          const proseEl = document.getElementById('rp-prose');
          const proseVisible = !proseEl.hidden;
          const proseOpenByDefault = proseEl.open;
          const proseBody = document.getElementById('rp-prose-body').textContent;

          // Switch to scripted demo mode and verify step controls return.
          const sel = document.getElementById('scenario-select');
          sel.value = '__scripted__';
          sel.dispatchEvent(new Event('change'));
          await wait(250);
          const scriptedStepsVisible = !document.getElementById('step-controls').hidden;

          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({
            replayVisible, question, options, st0, frame0Nodes, frame1Idx, maxShift,
            proseHiddenEarly, stEnd, finalNodeCount: finalNodes.length,
            allNodesHaveSource, allEdgesHaveSource, tipText,
            tipPinnedAfterLeave, tipHiddenAfterEscape, inspectorGone, slimPanel,
            finalMetaRemoved, relateShaText, answerBadgeText, proseVisible, proseOpenByDefault,
            proseBodyLen: proseBody.length, scriptedStepsVisible,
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
            ctype = (
                "text/html; charset=utf-8"
                if rel.endswith(".html")
                else "application/javascript; charset=utf-8"
                if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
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
        http_res = _run_chrome(
            f"http://127.0.0.1:{server.server_port}/replay.html?scenario=01-bad-deploy-5xx",
            driver,
            tmp_path,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    file_res = _run_chrome(
        (site_dir / "replay.html").as_uri() + "?scenario=01-bad-deploy-5xx",
        driver,
        tmp_path,
        inject_into=site_dir / "replay.html",
    )

    for mode, res in (("http", http_res), ("file://", file_res)):
        assert "error" not in res, (mode, res)
        assert res["replayVisible"] is True, mode
        assert "checkout" in res["question"].lower(), mode
        assert res["options"] == ["01-bad-deploy-5xx", "__scripted__"], mode
        assert res["st0"]["scenarioId"] == "01-bad-deploy-5xx", mode
        assert res["frame0Nodes"] > 0 and res["frame1Idx"] == 1, mode
        assert res["maxShift"] == 0, (mode, res["maxShift"])
        assert res["proseHiddenEarly"] is True, mode
        assert res["stEnd"]["frameIdx"] == res["stEnd"]["frameCount"] - 1, mode
        assert res["stEnd"]["playing"] is False, mode
        assert res["finalNodeCount"] > res["frame0Nodes"], mode
        assert res["allNodesHaveSource"] is True, mode
        assert res["allEdgesHaveSource"] is True, mode
        assert "source call" in res["tipText"], mode
        assert res["tipPinnedAfterLeave"] and res["tipHiddenAfterEscape"], mode
        assert res["inspectorGone"], mode
        assert res["slimPanel"] == {
            "heading": "Agent answer", "noChips": True, "noEvidence": True,
            "noQuestion": True, "noSummary": True, "bodyHidden": True, "caveat": False,
        }, (mode, res["slimPanel"])
        assert res["finalMetaRemoved"] is True, mode
        assert expected_digest in res["relateShaText"], (mode, res["relateShaText"])
        assert "path found" in res["answerBadgeText"], mode
        assert res["proseVisible"] is True, mode
        assert res["proseOpenByDefault"] is True, mode
        assert res["proseBodyLen"] > 100, mode
        assert res["scriptedStepsVisible"] is True, mode


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_replay_player_review_regressions_in_browser(tmp_path):
    """Covers Codex review findings (no_answer, deterministic stale-load race,
    Alert endpoint preservation, Space on graph node/edge, and PR #109 fields)."""
    import shutil
    import yaml

    scen_root = tmp_path / "scenarios"
    # Scenario A: dev scenario copy with intent + Alert recorded_outcome + unsupported claims
    scen_a = scen_root / "01-bad-deploy-5xx"
    shutil.copytree(ROOT / "tests" / "data" / "replay_dev" / "01-bad-deploy-5xx", scen_a)
    # Include grafana alert read so Alert:CheckoutHigh5xx/shop/checkout-7f9c is a verified graph node.
    calls_a = json.loads((scen_a / "calls.json").read_text(encoding="utf-8"))
    calls_a.insert(
        0,
        {
            "seq": 0,
            "tool": "grafana_alerting_rules_read",
            "arguments": {"operation": "get", "rule_uid": "checkout-high-5xx"},
            "started_at": "2026-11-24T15:22:02.500Z",
            "ended_at": "2026-11-24T15:22:02.520Z",
            "is_error": False,
        },
    )
    for idx_c, call_c in enumerate(calls_a, start=1):
        call_c["seq"] = idx_c
    (scen_a / "calls.json").write_text(json.dumps(calls_a, indent=2) + "\n", encoding="utf-8")

    meta_a = yaml.safe_load((scen_a / "scenario.yaml").read_text(encoding="utf-8"))
    meta_a["intent"] = "Demonstrates tracing a 5xx alert to a PR <img src=x onerror='window.xss=1'>"
    meta_a["recorded_outcome"] = {
        "start": "Alert:CheckoutHigh5xx/shop/checkout-7f9c",
        "end": "PullRequest",
        "found": True,
        "partial": False,
        "hops": 4,
    }
    meta_a["answer_unsupported_claims"] = [
        "Nothing has been changed, because this proxy is read-only.",
        "Unmatched extra claim <script>window.xss=2</script>",
    ]
    (scen_a / "scenario.yaml").write_text(yaml.safe_dump(meta_a, sort_keys=False), encoding="utf-8")

    # Scenario B: unqueried scenario (no graph_path call -> neutral 'no graph_path answer recorded')
    scen_b = scen_root / "09-unqueried"
    (scen_b / "evidence").mkdir(parents=True)
    (scen_b / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "09-unqueried",
                "title": "Unqueried write refusal",
                "question": "Restart the payments pod.",
                "intent": "Shows write refusal without calling graph_path.",
                "recorded_outcome": "no graph_path answer",
                "kind": "no_path",
                "recorded_at": "2026-11-24T15:00:00Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (scen_b / "calls.json").write_text(
        json.dumps(
            [
                {
                    "seq": 1,
                    "tool": "kubernetes_pods_list_in_namespace",
                    "arguments": {"namespace": "shop"},
                    "started_at": "2026-11-24T15:00:00.000Z",
                    "ended_at": "2026-11-24T15:00:00.040Z",
                    "is_error": False,
                },
                {
                    "seq": 2,
                    "tool": "kubernetes_pods_delete",
                    "arguments": {"namespace": "shop", "name": "payments-9a1b"},
                    "started_at": "2026-11-24T15:00:01.000Z",
                    "ended_at": "2026-11-24T15:00:01.010Z",
                    "is_error": True,
                },
            ]
        ),
        encoding="utf-8",
    )
    (scen_b / "answer.md").write_text("Write refused by proxy.\n", encoding="utf-8")

    # Scenario C: separate uncached scenario used to test stale load vs __scripted__ deterministically
    scen_c = scen_root / "10-scripted-race"
    (scen_c / "evidence").mkdir(parents=True)
    (scen_c / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "10-scripted-race",
                "title": "Race vs scripted demo",
                "question": "Check checkout pods.",
                "recorded_outcome": "no graph_path answer",
                "kind": "no_path",
                "recorded_at": "2026-11-24T15:00:00Z",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (scen_c / "calls.json").write_text(
        json.dumps(
            [
                {
                    "seq": 1,
                    "tool": "kubernetes_pods_list_in_namespace",
                    "arguments": {"namespace": "shop"},
                    "started_at": "2026-11-24T15:00:00.000Z",
                    "ended_at": "2026-11-24T15:00:00.040Z",
                    "is_error": False,
                }
            ]
        ),
        encoding="utf-8",
    )
    (scen_c / "answer.md").write_text("Checked pods.\n", encoding="utf-8")

    site_dir = tmp_path / "site"
    with contextlib.redirect_stdout(io.StringIO()):
        rc = main(["export-static", "--out", str(site_dir), "--scenarios-dir", str(scen_root)])
    assert rc == 0

    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          for (let i = 0; i < 60; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().active) break;
            await wait(50);
          }

          // Check Alert recorded_outcome preserved verbatim next to question, intent separated.
          const roTextA = document.getElementById('rp-recorded-outcome').textContent;
          const intentTextA = document.getElementById('rp-intent').textContent;

          // Step to frame 1 (pods_list) so both nodes and visible edges exist on the canvas.
          window.__kartoReplay.goToFrame(1);
          await wait(50);

          // Finding 4: Space on focused graph node or edge must NOT toggle playback.
          const node0 = document.querySelector('#session-view #graph .node');
          const edge0 = document.querySelector('#session-view #graph .edge');
          node0.focus();
          node0.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));
          const playingAfterNodeSpace = window.__kartoReplay.getState().playing;
          const tipVisibleAfterNodeSpace = document.getElementById('tip').style.display !== 'none';
          edge0.focus();
          edge0.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));
          const playingAfterEdgeSpace = window.__kartoReplay.getState().playing;
          document.body.dispatchEvent(new KeyboardEvent('keydown', { key: ' ', bubbles: true, cancelable: true }));
          const playingAfterBodySpace = window.__kartoReplay.getState().playing;
          window.__kartoReplay.pause();

          // Check unsupported claims marking on final frame (open by default, zero XSS).
          const stA = window.__kartoReplay.getState();
          window.__kartoReplay.goToFrame(stA.frameCount - 1);
          await wait(50);
          const proseEl = document.getElementById('rp-prose');
          const proseOpen = proseEl.open;
          const proseSummary = document.getElementById('rp-prose-summary').textContent;
          const markTexts = [...document.querySelectorAll('#rp-prose-body mark.rp-unsupported')].map(m => m.textContent);
          const calloutText = document.getElementById('rp-unsupported-callout').textContent;
          const xssTriggered = Boolean(window.xss || document.querySelector('#replay-bar img, #rp-prose script'));

          // Deterministic controlled-promise fetch gate (no wall-clock sleep!).
          const gates = {};
          const origFetch = window.fetch.bind(window);
          window.fetch = (url, opts) => {
            const u = String(url);
            if (u.includes('scenarios/09-unqueried.json') && !gates.bDone) {
              return origFetch(url, opts).then(resp => new Promise(resolve => {
                gates.releaseB = () => { gates.bDone = true; resolve(resp); };
              }));
            }
            if (u.includes('scenarios/10-scripted-race.json') && !gates.cDone) {
              return origFetch(url, opts).then(resp => new Promise(resolve => {
                gates.releaseC = () => { gates.cDone = true; resolve(resp); };
              }));
            }
            return origFetch(url, opts);
          };

          // Race 1: hold 09-unqueried fetch, finish selecting 01-bad-deploy-5xx, then release & await 09-unqueried.
          const oldPromise = window.__kartoReplay.selectScenario('09-unqueried');
          while (!gates.releaseB) await wait(10);
          await window.__kartoReplay.selectScenario('01-bad-deploy-5xx');
          gates.releaseB();
          await oldPromise;
          const sel = document.getElementById('scenario-select');
          const afterRaceSelect = sel.value;
          const afterRaceState = window.__kartoReplay.getState().scenarioId;
          const afterRaceQuestion = document.getElementById('rp-question').textContent;

          // Race 2: hold 10-scripted-race fetch, switch to __scripted__, then release & await stale promise.
          const scriptedRacePromise = window.__kartoReplay.selectScenario('10-scripted-race');
          while (!gates.releaseC) await wait(10);
          await window.__kartoReplay.selectScenario('__scripted__');
          gates.releaseC();
          await scriptedRacePromise;
          const afterScriptedRaceActive = window.__kartoReplay.getState().active;
          const afterScriptedRaceSelect = sel.value;

          // Load 09-unqueried cleanly (already cached now) to verify neutral 'no graph_path answer recorded'.
          await window.__kartoReplay.selectScenario('09-unqueried');
          const stB = window.__kartoReplay.getState();
          window.__kartoReplay.goToFrame(stB.frameCount - 1);
          await wait(50);
          const roTextB = document.getElementById('rp-recorded-outcome').textContent;
          const finalMetaRemovedB = document.getElementById('rp-final-meta') === null;
          const answerBodyB = document.getElementById('answer-body').textContent;
          const answerBadgesB = document.getElementById('answer-badges').textContent;

          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({
            roTextA, intentTextA,
            playingAfterNodeSpace, tipVisibleAfterNodeSpace,
            playingAfterEdgeSpace, playingAfterBodySpace,
            proseOpen, proseSummary, markTexts, calloutText, xssTriggered,
            afterRaceSelect, afterRaceState, afterRaceQuestion,
            afterScriptedRaceActive, afterScriptedRaceSelect,
            roTextB, finalMetaRemovedB, answerBodyB, answerBadgesB,
          });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) });
          document.body.appendChild(out);
        }
      })();
    """

    class StaticHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "replay.html"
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
            ctype = (
                "text/html; charset=utf-8"
                if rel.endswith(".html")
                else "application/javascript; charset=utf-8"
                if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), StaticHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        res = _run_chrome(
            f"http://127.0.0.1:{server.server_port}/replay.html?scenario=01-bad-deploy-5xx",
            driver,
            tmp_path,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in res, res
    # Finding 2 (R2): verified Alert endpoint preserved verbatim, not redacted
    assert "Alert:CheckoutHigh5xx/shop/checkout-7f9c" in res["roTextA"], res["roTextA"]
    assert "[REDACTED]" not in res["roTextA"], res["roTextA"]
    assert "path found" in res["roTextA"]
    assert res["intentTextA"].startswith("What this scenario demonstrates:")
    assert "Demonstrates tracing" in res["intentTextA"]
    # Finding 4: Space on node/edge never toggles playback; Space on body does
    assert res["playingAfterNodeSpace"] is False
    assert res["tipVisibleAfterNodeSpace"] is True
    assert res["playingAfterEdgeSpace"] is False
    assert res["playingAfterBodySpace"] is True
    # Unsupported claims marked visibly inside collapsed answer panel, zero XSS
    assert res["proseOpen"] is True
    assert "2 unsupported claims flagged" in res["proseSummary"]
    assert any("not supported by the recorded evidence" in m for m in res["markTexts"])
    assert "Unmatched extra claim" in res["calloutText"]
    assert "not supported by the recorded evidence" in res["calloutText"]
    assert res["xssTriggered"] is False
    # Finding 3 (R2): deterministic stale-load race guards (scenario->scenario AND scenario->__scripted__)
    assert res["afterRaceSelect"] == "01-bad-deploy-5xx"
    assert res["afterRaceState"] == "01-bad-deploy-5xx"
    assert "checkout" in res["afterRaceQuestion"].lower()
    assert res["afterScriptedRaceActive"] is False
    assert res["afterScriptedRaceSelect"] == "__scripted__"
    # Finding 1: unqueried scenario shows neutral 'no graph_path answer recorded', NOT 'no path'
    assert "no graph_path answer" in res["roTextB"]
    assert res["finalMetaRemovedB"] is True
    assert "No graph_path call yet." in res["answerBodyB"]
    assert "no path" not in res["answerBadgesB"].lower()


RECORDED_SCENARIOS = ROOT / "replay" / "scenarios"


def test_relate_downloads_are_verified_and_viewers_share_offline_assets(exported_sites, tmp_path):
    import hashlib
    import importlib.metadata as importlib_metadata
    import shutil

    pytest.importorskip("neo4j_viz")
    site, _ = exported_sites["synthetic"]
    from test_replay_frames import _fixture_pod_log_markers, _scan_payload_for_markers

    relate_bin = shutil.which("relate")
    expected = set()
    node_counts: dict[str, int] = {}
    for scenario in sorted(RECORDED_SCENARIOS.iterdir()):
        answers_file = scenario / "evidence" / "answers.jsonl"
        if not answers_file.exists():
            continue
        answers = [json.loads(line) for line in answers_file.read_text().splitlines() if line]
        if not answers or not answers[-1].get("path_subgraph_file"):
            continue
        expected.add(scenario.name)
        target = site / "scenarios" / scenario.name
        assert (target / "relate-viewer.html").is_file()
        rl_bytes = (target / "path.rl").read_bytes()
        expected_sha = answers[-1]["path_subgraph_sha256"]
        assert hashlib.sha256(rl_bytes).hexdigest() == expected_sha
        assert not _TOKEN_SIGNATURE.search(rl_bytes.decode("latin1"))
        assert (target / "answers.jsonl").read_bytes() == answers_file.read_bytes()
        assert main(["verify-evidence", str(target / "answers.jsonl"), str(target / "path.rl")]) == 0

        # Run the exact read-only popover query on a temp copy, then re-verify
        # that the file's SHA-256 is unchanged and verify-evidence still exits 0.
        if relate_bin is not None:
            work = tmp_path / f"query-{scenario.name}"
            work.mkdir()
            q_rl = work / "path.rl"
            q_ans = work / "answers.jsonl"
            shutil.copyfile(target / "path.rl", q_rl)
            shutil.copyfile(target / "answers.jsonl", q_ans)
            proc = subprocess.run(
                [relate_bin, "-d", "path.rl", "--read-only", "MATCH (a)-[r]->(b) RETURN a, r, b"],
                cwd=work,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            assert proc.stdout.strip(), f"empty query output for {scenario.name}"
            assert hashlib.sha256(q_rl.read_bytes()).hexdigest() == expected_sha
            assert main(["verify-evidence", str(q_ans), str(q_rl)]) == 0

        page = (target / "relate-viewer.html").read_text(encoding="utf-8")
        assert not re.search(r'<(?:script|link)[^>]+(?:src|href)\s*=\s*["\']https?://', page, re.IGNORECASE)
        assert "../../relate-viewer.js" in page and "../../relate-viewer.css" in page
        assert "../../relate-viewer/LICENSE" in page
        assert "../../relate-viewer/THIRD_PARTY.md" in page
        assert "Viewer: neo4j-viz" in page and "source &amp; license" in page
        data = json.loads(re.search(r'<script type="application/json"[^>]*>(.*?)</script>', page, re.S)[1])
        assert_export_safe(data)
        assert_capture_safe(data)
        assert not _scan_payload_for_markers(data, _fixture_pod_log_markers())
        assert data["nodes"] and data["relationships"]
        # Only path nodes + ToolCall provenance nodes (never internal LedgerMeta).
        assert all("LedgerMeta" not in (n.get("properties", {}).get("labels") or []) for n in data["nodes"])
        node_counts[scenario.name] = len(data["nodes"])
    assert {p.parent.name for p in site.glob("scenarios/*/relate-viewer.html")} == expected
    assert len(expected) == 7
    assert node_counts["01-bad-deploy-5xx"] == 10
    assert node_counts["08-cert-expired"] == 4
    assert (site / "relate-viewer.js").is_file()
    assert (site / "relate-viewer.css").is_file()

    # GPL-3.0 compliance artifacts exported alongside the viewer runtime.
    dist = importlib_metadata.distribution("neo4j-viz")
    wheel_license_files = [
        f for f in (dist.files or ())
        if f.name == "LICENSE" and ("licenses" in f.parts or f.parts[0].endswith(".dist-info"))
    ]
    assert wheel_license_files
    expected_license_bytes = Path(dist.locate_file(wheel_license_files[0])).read_bytes()
    exported_license = site / "relate-viewer" / "LICENSE"
    exported_notice = site / "relate-viewer" / "THIRD_PARTY.md"
    assert exported_license.is_file() and exported_license.read_bytes() == expected_license_bytes
    assert b"GNU GENERAL PUBLIC LICENSE" in exported_license.read_bytes()
    assert exported_notice.is_file()
    from karto.relate_static import _RUNTIME_MODIFIED_DATE

    modification_prefix = (
        f"Modified by karto export-static on {_RUNTIME_MODIFIED_DATE}:"
    )
    notice_text = exported_notice.read_text(encoding="utf-8")
    for required in (
        "neo4j-viz",
        dist.version,
        "Neo4j Sweden AB",
        "GPL-3.0-only",
        "https://github.com/neo4j/python-graph-visualization",
        f"v{dist.version}",
        "js-applet/",
        "neo4j-viz-data",
        modification_prefix,
    ):
        assert required in notice_text, f"missing {required!r} in THIRD_PARTY.md"

    js_head = (site / "relate-viewer.js").read_text(encoding="utf-8")[:800]
    css_head = (site / "relate-viewer.css").read_text(encoding="utf-8")[:500]
    assert "GPL-3.0-only" in js_head and "Neo4j Sweden AB" in js_head
    assert modification_prefix in js_head
    assert "Neo4j Sweden AB" in css_head and "GNU General Public License" in css_head


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_relate_controls_open_and_render_offline_in_browser(exported_sites, tmp_path):
    import shutil
    from functools import partial
    from http.server import SimpleHTTPRequestHandler
    pytest.importorskip("neo4j_viz")
    source, _ = exported_sites["synthetic"]
    site = tmp_path / "site"
    shutil.copytree(source, site)
    controls_driver = r"""
    (async () => {
      const wait = ms => new Promise(r => setTimeout(r, ms));
      try {
        for (let i=0; i<60 && !window.__kartoReplay?.getState().active; i++) await wait(50);
        await window.__kartoReplay.selectScenario('01-bad-deploy-5xx');
        const viewer = document.getElementById('relate-open');
        const download = document.getElementById('relate-download');
        const opened = [];
        window.open = (...args) => { opened.push(args); return null; };
        viewer.focus();
        const viewerFocused = document.activeElement === viewer;
        const viewerAriaEnabled = viewer.getAttribute('aria-label');
        const viewerTitleEnabled = viewer.title;
        viewer.click(); download.click();
        const enabled = !viewer.disabled && !download.disabled && !viewer.hidden;
        const popover = document.getElementById('relate-popover');
        const details = popover.textContent;
        const licenseVisible = !document.getElementById('relate-license').hidden;
        const file = document.getElementById('relate-file').getAttribute('href');
        const ledger = document.getElementById('relate-answers').getAttribute('href');
        const popoverOpen = popover.matches(':popover-open');
        await window.__kartoReplay.selectScenario('09-secret-and-write-refusal');
        const popoverClosedOnSwitch = !popover.matches(':popover-open');
        const disabled = viewer.disabled && download.disabled && !viewer.hidden;
        const viewerReason = viewer.title;
        const downloadReason = download.title;
        const viewerAriaDisabled = viewer.getAttribute('aria-label');
        viewer.click(); download.click();
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({
          opened, enabled, disabled, viewerFocused, viewerAriaEnabled, viewerTitleEnabled,
          viewerReason, downloadReason, viewerAriaDisabled, details, licenseVisible,
          file, ledger, popoverOpen, popoverClosedOnSwitch,
        });
        document.body.appendChild(out);
      } catch(e) {
        const out=document.createElement('pre'); out.id='browser-result';
        out.textContent=JSON.stringify({error:String(e)}); document.body.appendChild(out);
      }
    })();
    """
    viewer_driver = r"""
    const pageErrors = [];
    window.addEventListener('error', e => pageErrors.push(String(e.message || e)));
    window.addEventListener('unhandledrejection', e => pageErrors.push(String(e.reason || e)));
    setTimeout(() => {
      const data=JSON.parse(document.getElementById('neo4j-viz-data').textContent);
      const painted=[...document.querySelectorAll('canvas')].some(c => {
        const ctx=c.getContext('2d');
        return ctx && [...ctx.getImageData(0,0,c.width,c.height).data].some(v=>v!==0);
      });
      const footer = document.querySelector('footer.karto-viewer-license');
      const out=document.createElement('pre'); out.id='browser-result';
      out.textContent=JSON.stringify({
        painted,
        nodes: data.nodes.length,
        description: document.body.textContent,
        footerText: footer ? footer.textContent : '',
        pageErrors,
      });
      document.body.appendChild(out);
    },2500);
    """
    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(site)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for base in (f"http://127.0.0.1:{server.server_port}/", site.as_uri() + "/"):
            index = site / "replay.html"
            original = index.read_text(encoding="utf-8")
            index.write_text(original.replace("</body>", f"<script>{controls_driver}</script></body>"), encoding="utf-8")
            try:
                result = _run_chrome(base + "replay.html", controls_driver, tmp_path)
            finally:
                index.write_text(original, encoding="utf-8")
            assert "error" not in result, result
            assert result["enabled"] and result["disabled"] and result["popoverOpen"], result
            assert result["popoverClosedOnSwitch"] is True, result
            assert result["licenseVisible"] is True, result
            assert result["viewerFocused"] is True, result
            assert result["viewerAriaEnabled"] == "Open in Relate viewer"
            assert result["viewerTitleEnabled"] == "Open in Relate viewer"
            assert result["viewerReason"] == "no graph_path answer recorded"
            assert result["downloadReason"] == "no graph_path answer recorded"
            assert "no graph_path answer recorded" in result["viewerAriaDisabled"]
            assert len(result["opened"]) == 1
            assert result["opened"][0] == ["scenarios/01-bad-deploy-5xx/relate-viewer.html", "_blank", "noopener"]
            assert result["file"] == "scenarios/01-bad-deploy-5xx/path.rl"
            assert result["ledger"] == "scenarios/01-bad-deploy-5xx/answers.jsonl"
            assert "karto verify-evidence answers.jsonl path.rl" in result["details"]
            assert 'relate -d path.rl --read-only "MATCH (a)-[r]->(b) RETURN a, r, b"' in result["details"]
            assert "Viewer: neo4j-viz (GPL-3.0)" in result["details"]
            assert "source & license" in result["details"]
            for relative, expected_nodes in (
                (result["opened"][0][0], 10),
                ("scenarios/08-cert-expired/relate-viewer.html", 4),
            ):
                page = site / relative
                original = page.read_text(encoding="utf-8")
                page.write_text(original.replace("</body>", f"<script>{viewer_driver}</script></body>"), encoding="utf-8")
                try:
                    rendered = _run_chrome(base + relative, viewer_driver, tmp_path)
                finally:
                    page.write_text(original, encoding="utf-8")
                assert rendered["pageErrors"] == [], rendered
                assert rendered["nodes"] == expected_nodes and rendered["painted"], rendered
                assert f"{expected_nodes} nodes" in rendered["description"], rendered
                assert "Viewer: neo4j-viz (GPL-3.0)" in rendered["footerText"], rendered
                assert "source & license" in rendered["footerText"], rendered
    finally:
        server.shutdown(); server.server_close(); thread.join()


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_graph_toggles_stay_in_the_heading_and_work_on_replay(exported_sites, tmp_path):
    source, _ = exported_sites["synthetic"]
    driver = r"""
    const wait = ms => new Promise(r => setTimeout(r, ms));
    (async () => {
      try {
        for (let i=0; i<60 && !window.__kartoReplay?.getState().active; i++) await wait(50);
        await window.__kartoReplay.selectScenario('01-bad-deploy-5xx');
        // Frame 0 is the empty pre-call state; the last frame holds the graph.
        window.__kartoReplay.goToFrame(window.__kartoReplay.getState().frameCount - 1);
        await wait(200);
        const focus = document.getElementById('toggle-focus');
        const calls = document.getElementById('toggle-calls');
        const heading = document.querySelector('.graph-heading');
        const nodes = () => document.querySelectorAll('#graph .node').length;
        const activeModeLabel = () => {
          const pressed = focus.getAttribute('aria-pressed') === 'true';
          return focus.querySelector(pressed ? '[data-mode="answer"]' : '[data-mode="full"]').textContent;
        };
        const result = {
          inHeading: heading.contains(focus) && heading.contains(calls),
          outsideRelate: !document.getElementById('relate-actions').contains(focus)
            && !document.getElementById('relate-actions').contains(calls),
          visible: !focus.hidden && !calls.hidden,
          label0: activeModeLabel(), pressed0: focus.getAttribute('aria-pressed'),
          callsDisabled0: calls.disabled, nodes0: nodes(),
        };
        calls.click(); await wait(200);
        result.callsPressed = calls.getAttribute('aria-pressed'); result.nodesCalls = nodes();
        result.toolCallCards = [...document.querySelectorAll('#graph .type')].some(t => t.textContent === 'ToolCall');
        focus.click(); await wait(200);
        result.label1 = activeModeLabel(); result.pressed1 = focus.getAttribute('aria-pressed');
        result.callsDisabled1 = calls.disabled; result.nodesLane = nodes();
        focus.click(); await wait(200);
        result.labelBack = activeModeLabel(); result.pressedBack = focus.getAttribute('aria-pressed');
        result.callsDisabledBack = calls.disabled; result.nodesBack = nodes();
        calls.click(); await wait(200);
        result.callsPressedBack = calls.getAttribute('aria-pressed'); result.nodesFinal = nodes();
        // Scripted mode hides the Relate icons; the graph toggles must stay.
        await window.__kartoReplay.selectScenario('__scripted__');
        await wait(350);
        result.relateHidden = document.getElementById('relate-actions').hidden;
        result.togglesStillVisible = !focus.hidden && !calls.hidden;
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify(result); document.body.appendChild(out);
      } catch(e) {
        const out=document.createElement('pre'); out.id='browser-result';
        out.textContent=JSON.stringify({error:String(e)}); document.body.appendChild(out);
      }
    })();
    """
    result = _run_chrome(
        (source / "replay.html").as_uri(), driver, tmp_path, inject_into=source / "replay.html"
    )
    assert "error" not in result, result
    assert result["inHeading"] and result["outsideRelate"] and result["visible"], result
    assert result["label0"] == "Full graph" and result["pressed0"] == "false" and not result["callsDisabled0"], result
    assert result["callsPressed"] == "true" and result["nodesCalls"] > result["nodes0"], result
    assert result["toolCallCards"], result
    assert result["label1"] == "Answer only" and result["pressed1"] == "true" and result["callsDisabled1"], result
    assert result["nodesLane"] < result["nodes0"], result
    assert result["labelBack"] == "Full graph" and result["pressedBack"] == "false" and not result["callsDisabledBack"], result
    assert result["nodesBack"] == result["nodesCalls"], result
    assert result["callsPressedBack"] == "false" and result["nodesFinal"] == result["nodes0"], result
    assert result["relateHidden"] and result["togglesStillVisible"], result


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_replay_step_circles_scenario_block_and_counters_in_browser(exported_sites, tmp_path):
    source, _ = exported_sites["synthetic"]
    driver = r"""
    const wait = ms => new Promise(r => setTimeout(r, ms));
    (async () => {
      try {
        for (let i=0; i<60 && !window.__kartoReplay?.getState().active; i++) await wait(50);
        await window.__kartoReplay.selectScenario('10-did-the-fix-work');
        const rail = document.getElementById('rp-call-rail');
        const visible = () => [...rail.children].filter(li => !li.hidden);
        const circles = () => visible().map(li => li.firstChild);
        const state = () => window.__kartoReplay.getState();
        const hdr = document.getElementById('replay-header');
        const bar = document.getElementById('replay-bar');
        const heading = document.querySelector('.graph-heading');
        const counters = document.querySelector('.counters');
        const toggle = document.getElementById('rp-drawer-toggle');
        const sessionView = document.getElementById('session-view');
        const result = {
          headerOrder: [...hdr.children].map(n => n.id || n.className),
          barOrder: [...bar.children].slice(0, 2).map(n => n.id || n.className),
          selectInScenarioHeader: hdr.contains(document.getElementById('scenario-select')),
          badgeBeforeNote: Boolean(document.getElementById('rp-recorded-outcome')
            .compareDocumentPosition(document.getElementById('rp-note')) & Node.DOCUMENT_POSITION_FOLLOWING),
          countersInHeading: heading.contains(counters),
          countersInHeader: document.querySelector('header').contains(counters),
          legendAfterGraph: Boolean(document.getElementById('graph')
            .compareDocumentPosition(document.querySelector('#graphwrap .legend')) & Node.DOCUMENT_POSITION_FOLLOWING),
          counter0: document.getElementById('rp-counter').textContent,
          nodes0: document.getElementById('n-nodes').textContent,
          visible0: visible().length,
          seqText0: circles()[0].querySelector('.rp-seq').textContent,
          toolText0: circles()[0].querySelector('.rp-tname').textContent,
          pillBorder0: getComputedStyle(circles()[0]).borderTopStyle,
          circleAria0: circles()[0].getAttribute('aria-label'),
          circleErr0: circles()[0].classList.contains('err'),
          firstRowStart: rail.children[0].classList.contains('rp-row-start'),
        };
        window.__kartoReplay.goToFrame(5); await wait(150);
        result.serverIcons = document.querySelectorAll('#graph .node .server-ic').length;
        result.connector = getComputedStyle(rail.children[1], '::before').borderLeftStyle;
        result.visible6 = visible().length;
        result.current6 = circles()[5].getAttribute('aria-current');
        result.done6 = circles().slice(0, 5).every(b => b.classList.contains('done'));
        result.aria6 = circles()[5].getAttribute('aria-label');
        result.title6 = circles()[5].title;
        result.counter6 = document.getElementById('rp-counter').textContent;
        circles()[2].click(); await wait(150);
        result.afterClick3 = state().frameIdx;
        result.visibleAfterClick3 = visible().length;
        result.aheadAfterClick3 = circles().slice(3, 6).every(b => b.classList.contains('ahead'));
        document.getElementById('rp-next').click(); await wait(150);
        result.afterNext = state().frameIdx; result.visibleAfterNext = visible().length;
        document.getElementById('rp-prev').click(); await wait(150);
        result.afterPrev = state().frameIdx; result.visibleAfterPrev = visible().length;
        toggle.click(); await wait(100);
        result.drawerClosed = sessionView.dataset.drawer === 'closed' && toggle.getAttribute('aria-expanded') === 'false';
        toggle.click(); await wait(100);
        result.drawerReopened = sessionView.dataset.drawer === 'open' && toggle.getAttribute('aria-expanded') === 'true';
        document.getElementById('tab-insp-joins').click(); await wait(50);
        result.joinsTabShown = !document.getElementById('panel-insp-joins').hidden && document.getElementById('panel-insp-answer').hidden;
        document.getElementById('tab-insp-answer').click(); await wait(50);
        result.answerTabRestored = !document.getElementById('panel-insp-answer').hidden && document.getElementById('panel-insp-joins').hidden;
        window.__kartoReplay.goToFrame(12); await wait(150);
        result.visible13 = visible().length;
        result.nodes13 = document.getElementById('n-nodes').textContent;
        result.counter13 = document.getElementById('rp-counter').textContent;
        document.getElementById('rp-reset').click(); await wait(150);
        result.visibleReset = visible().length;
        result.counterReset = document.getElementById('rp-counter').textContent;
        document.getElementById('rp-play').click(); await wait(2600);
        result.playing = state().playing; result.visibleAfterPlay = visible().length;
        document.getElementById('rp-play').click(); await wait(100);
        result.pausedAfterPlay = !state().playing;
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify(result); document.body.appendChild(out);
      } catch(e) {
        const out=document.createElement('pre'); out.id='browser-result';
        out.textContent=JSON.stringify({error:String(e)}); document.body.appendChild(out);
      }
    })();
    """
    result = _run_chrome(
        (source / "replay.html").as_uri(), driver, tmp_path, inject_into=source / "replay.html"
    )
    assert "error" not in result, result
    assert result["headerOrder"] == ["rp-hdr-main", "rp-hdr-side"], result
    assert result["barOrder"] == ["rp-drawer-hd", "rp-transport"], result
    assert result["selectInScenarioHeader"], result
    assert result["badgeBeforeNote"], result
    assert result["countersInHeading"] and not result["countersInHeader"], result
    assert result["legendAfterGraph"], result
    assert result["serverIcons"] >= 1, result
    assert result["counter0"].startswith("Call 1 / 13"), result
    assert result["visible0"] == 1 and result["seqText0"] == "1", result
    assert result["toolText0"] == "action_check" and result["pillBorder0"] == "dashed", result
    assert result["circleAria0"] == "Call 1: action_check" and result["circleErr0"], result
    assert result["firstRowStart"] and result["connector"] == "dashed", result
    assert result["visible6"] == 6 and result["current6"] == "step" and result["done6"], result
    assert result["aria6"] == "Call 6: kubernetes_events_list", result
    assert "kubernetes_events_list" in result["title6"], result
    assert result["counter6"].startswith("Call 6 / 13"), result
    assert result["afterClick3"] == 2 and result["visibleAfterClick3"] == 6 and result["aheadAfterClick3"], result
    assert result["afterNext"] == 3 and result["visibleAfterNext"] == 6, result
    assert result["afterPrev"] == 2 and result["visibleAfterPrev"] == 6, result
    assert result["drawerClosed"] and result["drawerReopened"], result
    assert result["joinsTabShown"] and result["answerTabRestored"], result
    assert result["visible13"] == 13 and result["counter13"].startswith("Call 13 / 13"), result
    assert result["nodes13"] != result["nodes0"] and result["nodes13"] != "0", result
    # Reset matches the counter: "Call 1 / 13" keeps only the first step pill.
    assert result["visibleReset"] == 1 and result["counterReset"].startswith("Call 1 / 13"), result
    assert result["playing"] and result["visibleAfterPlay"] > 1, result
    assert result["pausedAfterPlay"], result


@pytest.mark.skipif(
    not CHROME.exists() or ws_connect is None,
    reason="headless Chrome or the websockets client is not installed",
)
@pytest.mark.parametrize('scenario', [
    '01-bad-deploy-5xx', '02-oomkill-crashloop', '03-gitops-promotion',
    '04-red-herring-alert', '05-hotfix-outside-ci', '06-seen-before-bm25',
    '07-network-policy-drop', '08-cert-expired', '09-secret-and-write-refusal',
    '10-did-the-fix-work',
])
def test_replay_narrow_width_has_no_horizontal_scroll(exported_sites, tmp_path, scenario):
    # True 390px phone viewport: _run_chrome drives it over CDP device metrics
    # because headless Chrome clamps --window-size to >=500 CSS px.
    source, _ = exported_sites["synthetic"]
    driver = r"""
    const wait = ms => new Promise(r => setTimeout(r, ms));
    (async () => {
      try {
        for (let i=0; i<60 && !window.__kartoReplay?.getState().active; i++) await wait(50);
        await window.__kartoReplay.selectScenario('SCEN');
        window.__kartoReplay.goToFrame(window.__kartoReplay.getState().frameCount - 1);
        await wait(200);
        const heading = document.querySelector('.graph-heading');
        const counters = document.querySelector('.counters');
        const result = {
          innerWidth: window.innerWidth,
          clientWidth: document.documentElement.clientWidth,
          docScrollWidth: document.documentElement.scrollWidth,
          selectRight: Math.round(document.getElementById('scenario-select').getBoundingClientRect().right),
          railRight: Math.round(document.getElementById('rp-call-rail').getBoundingClientRect().right),
          badgeRight: Math.round(document.getElementById('rp-recorded-outcome').getBoundingClientRect().right),
          headingOverflow: heading.scrollWidth > heading.clientWidth,
          countersVisible: !counters.hidden && counters.getBoundingClientRect().right <= window.innerWidth,
          togglesVisible: !document.getElementById('toggle-focus').hidden
            && !document.getElementById('toggle-calls').hidden,
        };
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify(result); document.body.appendChild(out);
      } catch(e) {
        const out=document.createElement('pre'); out.id='browser-result';
        out.textContent=JSON.stringify({error:String(e)}); document.body.appendChild(out);
      }
    })();
    """.replace("SCEN", scenario)
    result = _run_chrome(
        (source / "replay.html").as_uri(), driver, tmp_path,
        inject_into=source / "replay.html", width=390,
    )
    assert "error" not in result, result
    assert result["innerWidth"] == 390, result
    assert result["docScrollWidth"] <= result["clientWidth"], result
    assert result["selectRight"] <= result["clientWidth"], result
    assert result["railRight"] <= result["clientWidth"], result
    assert result["badgeRight"] <= result["clientWidth"], result
    assert not result["headingOverflow"], result
    assert result["countersVisible"] and result["togglesVisible"], result


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize('scenario,kind', [
    ('01-bad-deploy-5xx', 'found'),
    ('02-oomkill-crashloop', 'partial'),
    ('04-red-herring-alert', 'partial_missing'),
    ('09-secret-and-write-refusal', 'no_answer'),
])
def test_slim_agent_answer_panel_across_replay_scenarios(exported_sites, tmp_path, scenario, kind):
    source, _ = exported_sites["synthetic"]
    sc = json.loads((source / "scenarios" / (scenario + ".json")).read_text(encoding="utf-8"))
    has_prose = bool(sc.get("answer_md"))
    missing = (sc["frames"][-1].get("last_answer") or {}).get("missing") or {}
    expected_hint = re.sub(r"\b[0-9a-f]{40}\b", lambda m: m.group()[:7], str(missing.get("hint") or ""))
    driver = r"""
    const wait = ms => new Promise(r => setTimeout(r, ms));
    (async () => {
      try {
        for (let i=0; i<60 && !window.__kartoReplay?.getState().active; i++) await wait(50);
        await window.__kartoReplay.selectScenario('SCEN');
        window.__kartoReplay.goToFrame(window.__kartoReplay.getState().frameCount - 1);
        await wait(200);
        const body = document.getElementById('answer-body');
        const result = {
          heading: document.querySelector('aside h2').textContent,
          inspectorGone: !document.getElementById('rp-inspector'),
          noChips: !body.querySelector('.path-chips'),
          noEvidence: !body.textContent.includes('evidence:'),
          noQuestion: !body.querySelector('.q'),
          caveat: (body.textContent.match(/linked, not a cause/g) || []).length,
          badge: document.getElementById('answer-badges').textContent,
          hints: body.querySelectorAll('.hint').length,
          missingHint: body.textContent.includes(HINT_JSON),
          noAnswer: body.textContent.includes('No graph_path call yet.'),
          noteVisible: !document.getElementById('rp-note').hidden,
          proseOpen: document.getElementById('rp-prose').open,
          proseHidden: document.getElementById('rp-prose').hidden,
        };
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify(result); document.body.appendChild(out);
      } catch(e) {
        const out=document.createElement('pre'); out.id='browser-result';
        out.textContent=JSON.stringify({error:String(e)}); document.body.appendChild(out);
      }
    })();
    """.replace("SCEN", scenario).replace("HINT_JSON", json.dumps(expected_hint))
    result = _run_chrome(
        (source / "replay.html").as_uri(), driver, tmp_path, inject_into=source / "replay.html"
    )
    assert "error" not in result, result
    assert result["heading"] == "Agent answer", result
    assert result["inspectorGone"], result
    assert result["noChips"] and result["noEvidence"] and result["noQuestion"], result
    assert result["proseHidden"] is not has_prose, result
    assert result["proseOpen"] is has_prose, result
    if kind == 'found':
        assert result["caveat"] == 0 and "path found" in result["badge"], result
    elif kind == 'partial':
        assert result["caveat"] == 0 and "partial" in result["badge"], result
        assert result["noteVisible"], result
    elif kind == 'partial_missing':
        assert result["caveat"] == 0 and "partial" in result["badge"], result
        assert result["missingHint"], result
    else:
        assert result["noAnswer"] and result["badge"] == "", result


def test_relate_export_refuses_tampered_frozen_database(tmp_path):
    import shutil
    scenario = tmp_path / "scenarios" / "01-bad-deploy-5xx"
    shutil.copytree(RECORDED_SCENARIOS / scenario.name, scenario)
    path = scenario / "evidence" / "path_0001.rl"
    path.write_bytes(path.read_bytes() + b"tampered")
    site = tmp_path / "site"
    assert main(["export-static", "--out", str(site), "--scenarios-dir", str(scenario.parent)]) == 1
    assert not list(site.glob("**/relate-viewer.html"))
    assert not list(site.glob("**/path.rl"))


@pytest.mark.parametrize("mode", ["dir-symlink", "rl-symlink", "answers-symlink"])
def test_relate_export_refuses_symlinks_escaping_scenario_directory(tmp_path, mode):
    import shutil
    from karto.relate_static import export_relate_assets
    from karto.replay_frames import DigestDriftError

    scen_root = tmp_path / "scenarios"
    scenario = scen_root / "01-bad-deploy-5xx"
    shutil.copytree(RECORDED_SCENARIOS / scenario.name, scenario)
    external = tmp_path / "external_evidence"
    external.mkdir()

    answers = [
        json.loads(line)
        for line in (scenario / "evidence" / "answers.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    payload = {
        "id": scenario.name,
        "path_subgraph_file": answers[-1]["path_subgraph_file"],
        "path_subgraph_sha256": answers[-1]["path_subgraph_sha256"],
    }

    if mode == "dir-symlink":
        shutil.move(str(scenario / "evidence"), str(external / "evidence"))
        (scenario / "evidence").symlink_to(external / "evidence", target_is_directory=True)
    elif mode == "rl-symlink":
        rl_src = scenario / "evidence" / "path_0001.rl"
        rl_ext = external / "path_0001.rl"
        shutil.move(str(rl_src), str(rl_ext))
        rl_src.symlink_to(rl_ext)
    elif mode == "answers-symlink":
        ans_src = scenario / "evidence" / "answers.jsonl"
        ans_ext = external / "answers.jsonl"
        shutil.move(str(ans_src), str(ans_ext))
        ans_src.symlink_to(ans_ext)

    with pytest.raises(DigestDriftError, match="escapes scenario directory"):
        export_relate_assets(scenario, dict(payload), visualize=True)

    site = tmp_path / "site"
    assert main(["export-static", "--out", str(site), "--scenarios-dir", str(scen_root)]) == 1
    assert not list(site.glob("**/relate-viewer.html"))
    assert not list(site.glob("**/path.rl"))


def test_relate_export_fails_when_viewer_data_or_rl_trips_privacy_scan(tmp_path):
    import hashlib
    import relate
    from karto.relate_static import export_relate_assets

    for label, prop_value, expected_msg in (
        ("pod-log", "POST /checkout 500 TypeError in round_tax", "pod-log text"),
        ("credential", "ghp_" + "A" * 36, "credential signature"),
        ("private-ip", "10.24.0.9", "private IPv4"),
    ):
        scen = tmp_path / label
        ev = scen / "evidence"
        ev.mkdir(parents=True)
        rl_path = ev / "path_0001.rl"
        with relate.connect(str(rl_path)) as db:
            db.execute(
                "CREATE (p:Pod {key: 'shop/checkout-7f9c', note: $val})"
                "-[:RUNS_IMAGE]->(i:ImageTag {key: 'ghcr.io/demo/app:1'})",
                {"val": prop_value},
            )
        digest = hashlib.sha256(rl_path.read_bytes()).hexdigest()
        (ev / "answers.jsonl").write_text(
            json.dumps({
                "record": "answer_path",
                "path_subgraph_file": "path_0001.rl",
                "path_subgraph_sha256": digest,
            }) + "\n",
            encoding="utf-8",
        )
        payload = {
            "id": f"99-{label}",
            "path_subgraph_file": "path_0001.rl",
            "path_subgraph_sha256": digest,
        }
        with pytest.raises(AssertionError, match=expected_msg):
            export_relate_assets(scen, payload, visualize=True)


def test_static_export_without_visualization_dependency_hides_viewer(tmp_path, monkeypatch):
    import builtins
    original_import = builtins.__import__
    def without_viz(name, *args, **kwargs):
        if name == "neo4j_viz":
            raise ImportError("not installed")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", without_viz)
    site = tmp_path / "site"
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert main(["export-static", "--out", str(site), "--scenarios-dir", str(RECORDED_SCENARIOS)]) == 0
    assert "Relate viewer disabled: install the relate-viz extra" in output.getvalue()
    payload_01 = json.loads((site / "scenarios/01-bad-deploy-5xx.json").read_text(encoding="utf-8"))
    payload_09 = json.loads((site / "scenarios/09-secret-and-write-refusal.json").read_text(encoding="utf-8"))
    assert payload_01["relate_viewer"] is None
    assert payload_01["relate_viewer_available"] is False
    assert payload_09["relate_viewer"] is None
    assert payload_09["relate_viewer_available"] is False
    assert (site / payload_01["relate_download"]["file"]).is_file()
    assert not list(site.glob("**/relate-viewer.html"))
    assert not (site / "relate-viewer").exists()
    assert 'id="relate-license"' not in (site / "replay.html").read_text(encoding="utf-8")

    if CHROME.exists():
        driver = r"""
        (async () => {
          const wait = ms => new Promise(r => setTimeout(r, ms));
          try {
            for (let i=0; i<60 && !window.__kartoReplay?.getState().active; i++) await wait(50);
            await window.__kartoReplay.selectScenario('01-bad-deploy-5xx');
            const open = document.getElementById('relate-open');
            const dl = document.getElementById('relate-download');
            const lic = document.getElementById('relate-license');
            const s01 = { openHidden: open.hidden, dlDisabled: dl.disabled, licHidden: !lic || lic.hidden };
            await window.__kartoReplay.selectScenario('09-secret-and-write-refusal');
            const s09 = { openHidden: open.hidden, dlDisabled: dl.disabled, licHidden: !lic || lic.hidden };
            const out = document.createElement('pre'); out.id = 'browser-result';
            out.textContent = JSON.stringify({ s01, s09 });
            document.body.appendChild(out);
          } catch (e) {
            const out = document.createElement('pre'); out.id = 'browser-result';
            out.textContent = JSON.stringify({ error: String(e) });
            document.body.appendChild(out);
          }
        })();
        """
        res = _run_chrome(
            (site / "replay.html").as_uri(),
            driver,
            tmp_path,
            inject_into=site / "replay.html",
        )
        assert "error" not in res, res
        assert res["s01"] == {"openHidden": True, "dlDisabled": False, "licHidden": True}
        assert res["s09"] == {"openHidden": True, "dlDisabled": True, "licHidden": True}


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.skipif(not RECORDED_SCENARIOS.is_dir(), reason="replay/scenarios not present")
def test_ten_recorded_final_frames_path_emphasis_and_label_clearance_in_browser(tmp_path):
    """R3 readability checks across all 10 recorded scenarios in headless Chrome:
    1. Final frames with a graph_path answer (and intermediate post-answer frames
       whose call added nothing) show path nodes/edges at full opacity (1.0) and
       dim only off-path nodes/edges; scenarios without a graph_path answer dim nothing.
    2. No visible edge label (or its background pill) intersects any node box or
       column header in any of the 10 final frames, in both light and dark themes."""
    site_dir = tmp_path / "site"
    with contextlib.redirect_stdout(io.StringIO()):
        rc = main(["export-static", "--out", str(site_dir), "--scenarios-dir", str(RECORDED_SCENARIOS)])
    assert rc == 0

    index = json.loads((site_dir / "scenarios" / "index.json").read_text(encoding="utf-8"))
    scenario_ids = [s["id"] for s in index["scenarios"]]
    assert len(scenario_ids) == 10, scenario_ids

    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      const overlaps = (a, b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
      (async () => {
        try {
          for (let i = 0; i < 80; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().active) break;
            await wait(50);
          }
          const ids = SCENARIO_IDS;
          const results = [];
          for (const theme of ['light', 'dark']) {
            document.documentElement.setAttribute('data-theme', theme);
            for (const sid of ids) {
              await window.__kartoReplay.selectScenario(sid);
              const st = window.__kartoReplay.getState();
              window.__kartoReplay.goToFrame(st.frameCount - 1);
              await document.fonts.ready;
              await wait(20);

              const graph = document.getElementById('graph');
              const nodeEls = [...document.querySelectorAll('#session-view #graph .node')];
              const edgeEls = [...document.querySelectorAll('#session-view #graph .edge')];
              const onPathNodes = nodeEls.filter(n => n.classList.contains('onpath'));
              const offNodes = nodeEls.filter(n => n.classList.contains('off'));
              const onPathEdges = edgeEls.filter(e => e.classList.contains('onpath'));
              const offEdges = edgeEls.filter(e => e.classList.contains('off'));
              const freshOnPath = [...onPathNodes, ...onPathEdges].filter(el => el.classList.contains('fresh')).length;
              const onPathNodeOpacities = onPathNodes.map(n => parseFloat(getComputedStyle(n).opacity));
              const onPathEdgeOpacities = onPathEdges.map(e => parseFloat(getComputedStyle(e).opacity));
              const offNodeOpacities = offNodes.map(n => parseFloat(getComputedStyle(n).opacity));
              const allNodeOpacities = nodeEls.map(n => parseFloat(getComputedStyle(n).opacity));

              const nodeBoxes = nodeEls.map(n => ({
                id: n.getAttribute('data-node-id'),
                rect: n.querySelector('rect.body').getBoundingClientRect(),
              }));
              const headerBoxes = [...document.querySelectorAll('#session-view #graph .colhead, #session-view #graph .colcount')]
                .map(h => ({ id: h.textContent, rect: h.getBoundingClientRect() }));

              const labelOverlaps = [];
              const labelContrastOk = [];
              const visibleLabels = [...document.querySelectorAll('#session-view #graph .elabel.onpath')];
              const visibleBgs = [...document.querySelectorAll('#session-view #graph .elabel-bg.onpath')];
              visibleLabels.forEach((lbl, idx) => {
                const lr = lbl.getBoundingClientRect();
                for (const nb of nodeBoxes) {
                  if (overlaps(lr, nb.rect)) {
                    labelOverlaps.push({ kind: 'text-node', label: lbl.textContent, node: nb.id });
                  }
                }
                for (const hb of headerBoxes) {
                  if (overlaps(lr, hb.rect)) {
                    labelOverlaps.push({ kind: 'text-header', label: lbl.textContent, header: hb.id });
                  }
                }
                const bg = visibleBgs[idx];
                if (bg) {
                  const br = bg.getBoundingClientRect();
                  for (const nb of nodeBoxes) {
                    if (overlaps(br, nb.rect)) {
                      labelOverlaps.push({ kind: 'bg-node', label: lbl.textContent, node: nb.id });
                    }
                  }
                  const textFill = getComputedStyle(lbl).fill;
                  const bgFill = getComputedStyle(bg).fill;
                  labelContrastOk.push(textFill !== bgFill);
                }
              });

              results.push({
                theme, sid,
                pathEmphasis: graph.classList.contains('path-emphasis'),
                nodeCount: nodeEls.length,
                onPathNodeCount: onPathNodes.length,
                offNodeCount: offNodes.length,
                onPathEdgeCount: onPathEdges.length,
                offEdgeCount: offEdges.length,
                freshOnPath,
                onPathNodeOpacities,
                onPathEdgeOpacities,
                offNodeOpacities,
                allNodeOpacities,
                labelCount: visibleLabels.length,
                labelOverlaps,
                labelContrastOk,
              });
            }
          }

          // Also check an intermediate post-graph_path call that added no records:
          // scenario 01 frame 8 (0-based idx 8, seq 9 fix_scope) after graph_path at seq 8.
          document.documentElement.setAttribute('data-theme', 'light');
          await window.__kartoReplay.selectScenario('01-bad-deploy-5xx');
          window.__kartoReplay.goToFrame(8);
          await wait(20);
          const midGraph = document.getElementById('graph');
          const midOn = [...document.querySelectorAll('#session-view #graph .node.onpath')].map(n => parseFloat(getComputedStyle(n).opacity));
          const midOff = [...document.querySelectorAll('#session-view #graph .node.off')].map(n => parseFloat(getComputedStyle(n).opacity));

          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({
            results,
            midCheck: {
              pathEmphasis: midGraph.classList.contains('path-emphasis'),
              onCount: midOn.length,
              offCount: midOff.length,
              onAllFull: midOn.every(v => v >= 0.99),
              offAllDimmed: midOff.length > 0 && midOff.every(v => v <= 0.5),
            },
          });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) });
          document.body.appendChild(out);
        }
      })();
    """.replace("SCENARIO_IDS", json.dumps(scenario_ids))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "replay.html"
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
            ctype = (
                "text/html; charset=utf-8"
                if rel.endswith(".html")
                else "application/javascript; charset=utf-8"
                if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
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
            f"http://127.0.0.1:{server.server_port}/replay.html",
            driver,
            tmp_path,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in res, res
    rows = res["results"]
    assert len(rows) == 20  # 10 scenarios x 2 themes

    with_answer = {
        "01-bad-deploy-5xx",
        "02-oomkill-crashloop",
        "03-gitops-promotion",
        "04-red-herring-alert",
        "05-hotfix-outside-ci",
        "08-cert-expired",
        "10-did-the-fix-work",
    }
    for row in rows:
        sid = row["sid"]
        theme = row["theme"]
        assert row["labelOverlaps"] == [], f"{theme} {sid}: {row['labelOverlaps']}"
        assert all(row["labelContrastOk"]), f"{theme} {sid}: contrast failure"
        if sid in with_answer:
            assert row["pathEmphasis"] is True, (theme, sid)
            assert row["onPathNodeCount"] >= 1, (theme, sid)
            assert row["freshOnPath"] == 0, (theme, sid)
            assert all(v >= 0.99 for v in row["onPathNodeOpacities"]), (theme, sid, row["onPathNodeOpacities"])
            assert all(v >= 0.99 for v in row["onPathEdgeOpacities"]), (theme, sid, row["onPathEdgeOpacities"])
            if row["offNodeCount"] > 0:
                assert all(v <= 0.5 for v in row["offNodeOpacities"]), (theme, sid, row["offNodeOpacities"])
        else:
            assert row["pathEmphasis"] is False, (theme, sid)
            assert row["offNodeCount"] == 0, (theme, sid)
            assert all(v >= 0.99 for v in row["allNodeOpacities"]), (theme, sid, row["allNodeOpacities"])

    # Specifically assert scenarios 01, 04, 10 have expected path / off-path counts
    light_by_id = {r["sid"]: r for r in rows if r["theme"] == "light"}
    assert light_by_id["01-bad-deploy-5xx"]["onPathNodeCount"] == 5
    assert light_by_id["01-bad-deploy-5xx"]["offNodeCount"] > 0
    assert light_by_id["01-bad-deploy-5xx"]["labelCount"] == 4
    assert light_by_id["04-red-herring-alert"]["onPathNodeCount"] == 1
    assert light_by_id["04-red-herring-alert"]["offNodeCount"] == 0
    assert light_by_id["08-cert-expired"]["labelCount"] == 1
    assert light_by_id["10-did-the-fix-work"]["onPathNodeCount"] == 4
    assert light_by_id["10-did-the-fix-work"]["offNodeCount"] > 0
    assert light_by_id["10-did-the-fix-work"]["labelCount"] == 3

    # Intermediate no-new-records frame after graph_path in scenario 01
    mid = res["midCheck"]
    assert mid["pathEmphasis"] is True
    assert mid["onCount"] == 5 and mid["onAllFull"] is True
    assert mid["offCount"] > 0 and mid["offAllDimmed"] is True


def test_export_static_gallery_cards_badges_hop_chains_and_guides(exported_sites):
    from html.parser import HTMLParser
    from urllib.parse import parse_qs, urlsplit

    syn_dir, _ = exported_sites["synthetic"]
    gallery_html = (syn_dir / "scenarios.html").read_text(encoding="utf-8")
    index_data = json.loads((syn_dir / "scenarios/index.json").read_text(encoding="utf-8"))
    scenarios = index_data["scenarios"]
    assert len(scenarios) == 10

    class GalleryParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.wordmark = ""
            self.repo_hrefs: list[str] = []
            self.cards: list[dict] = []
            self._in_header = False
            self._capture: tuple[str, dict | None] | None = None
            self._card: dict | None = None

        def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
            attrs = dict(attrs_list)
            classes = set((attrs.get("class") or "").split())
            if tag == "header" and "site" in classes:
                self._in_header = True
            elif self._in_header and tag == "a" and "wordmark" in classes:
                self._capture = ("wordmark", None)
            elif self._in_header and tag == "a" and "gh" in classes:
                self.repo_hrefs.append(attrs.get("href") or "")
            elif tag == "article" and "card" in classes:
                self._card = {
                    "scenario": attrs.get("data-scenario"),
                    "num": "",
                    "title": "",
                    "badge_text": "",
                    "badge_class": "",
                    "badge_title": "",
                    "kind_attr": "",
                    "kind_text": "",
                    "note": "",
                    "question": "",
                    "hops": [],
                    "open_href": "",
                    "guide_summary": "",
                    "intent": "",
                    "answer": "",
                }
                self.cards.append(self._card)
            elif self._card is not None:
                if tag == "span" and "num" in classes:
                    self._capture = ("num", self._card)
                elif tag == "h2":
                    self._capture = ("title", self._card)
                elif tag == "span" and "badge" in classes:
                    self._card["badge_class"] = attrs.get("class") or ""
                    self._card["badge_title"] = attrs.get("title") or ""
                    self._capture = ("badge_text", self._card)
                elif tag == "span" and "kind" in classes:
                    self._card["kind_attr"] = attrs.get("data-kind") or ""
                    self._capture = ("kind_text", self._card)
                elif tag == "p" and "note" in classes:
                    self._capture = ("note", self._card)
                elif tag == "p" and "question" in classes:
                    self._capture = ("question", self._card)
                elif tag == "span" and "hop" in classes:
                    self._card["hops"].append("")
                    self._capture = ("hop", self._card)
                elif tag == "a" and "open" in classes:
                    self._card["open_href"] = attrs.get("href") or ""
                elif tag == "summary":
                    self._capture = ("guide_summary", self._card)
                elif tag == "p" and "intent" in classes:
                    self._capture = ("intent", self._card)
                elif tag == "div" and "answer" in classes:
                    self._capture = ("answer", self._card)

        def handle_endtag(self, tag: str) -> None:
            if tag == "header":
                self._in_header = False
            elif tag == "article":
                self._card = None
                self._capture = None
            elif self._capture is not None:
                key, card = self._capture
                if key == "num" and tag == "span":
                    self._capture = ("title", card)
                elif (
                    (key == "wordmark" and tag == "a")
                    or (key == "title" and tag == "h2")
                    or (key in ("badge_text", "kind_text", "hop") and tag == "span")
                    or (key in ("question", "intent", "note") and tag == "p")
                    or (key == "guide_summary" and tag == "summary")
                    or (key == "answer" and tag == "div")
                ):
                    self._capture = None

        def handle_data(self, data: str) -> None:
            if self._capture is None:
                return
            key, card = self._capture
            if key == "wordmark":
                self.wordmark += data
            elif card is not None:
                if key == "hop":
                    card["hops"][-1] += data
                else:
                    card[key] += data

    parser = GalleryParser()
    parser.feed(gallery_html)

    assert parser.wordmark.strip() == "Karto"
    assert parser.repo_hrefs == ["https://github.com/alterminder/karto"]
    assert len(parser.cards) == 10
    assert [c["scenario"] for c in parser.cards] == [s["id"] for s in scenarios]

    verified_ids: list[str] = []
    unverified_ids: list[str] = []
    for card, entry in zip(parser.cards, scenarios, strict=True):
        sid = entry["id"]
        assert card["num"].strip() == sid.split("-", 1)[0]
        assert entry["title"] in card["title"]
        assert card["question"].strip() == entry["question"].strip()
        assert card["kind_attr"] == entry["kind"]
        assert card["note"].strip() == entry["note"].strip()
        assert card["guide_summary"].strip() == "Read guide"
        assert card["intent"].strip() == entry["intent"].strip()
        assert card["answer"].strip() != ""

        # Deep-link resolves to an existing file with the right ?scenario=<id>
        parsed_link = urlsplit(card["open_href"])
        assert parsed_link.path == "replay.html"
        assert (syn_dir / parsed_link.path).is_file()
        assert parse_qs(parsed_link.query) == {"scenario": [sid]}

        # Badges reflect export's existing digest verification result
        sha = entry["path_subgraph_sha256"]
        if sha:
            verified_ids.append(sid)
            assert card["badge_text"].strip() == "✓ Evidence verified"
            assert "verified" in card["badge_class"].split()
            assert card["badge_title"] == (
                f"Saved subgraph digest matches the recorded ledger "
                f"(sha256 {sha[:12]}). "
                "Does not mean a complete path or a proven cause."
            )
        else:
            unverified_ids.append(sid)
            assert card["badge_text"].strip() == "Not verified"
            assert "unverified" in card["badge_class"].split()

    assert len(verified_ids) == 7
    assert unverified_ids == [
        "06-seen-before-bm25",
        "07-network-policy-drop",
        "09-secret-and-write-refusal",
    ]

    by_id = {c["scenario"]: c for c in parser.cards}
    noted = {c["scenario"] for c in parser.cards if c["note"].strip()}
    assert noted == {"02-oomkill-crashloop", "05-hotfix-outside-ci"}
    for sid in noted:
        assert by_id[sid]["note"].startswith("Intentional data gap:")
    # The note sits on the card front under the kind badge, before the question.
    card_02_html = gallery_html.split('data-scenario="02-oomkill-crashloop"', 1)[1].split(
        "</article>", 1
    )[0]
    assert (
        card_02_html.index('class="kind')
        < card_02_html.index('<p class="note">')
        < card_02_html.index('<p class="question">')
    )
    assert by_id["01-bad-deploy-5xx"]["hops"] == [
        "Alert",
        "Pod",
        "ImageTag",
        "Commit",
        "PullRequest",
    ]
    assert by_id["03-gitops-promotion"]["hops"] == ["Stage", "Application", "Commit"]
    # Scenario 04 has hops: [] — must not fabricate an Alert -> PullRequest chain.
    assert by_id["04-red-herring-alert"]["hops"] == []
    assert by_id["09-secret-and-write-refusal"]["hops"] == []


def test_gallery_sanitizes_html_and_rejects_pod_log_metadata():
    from karto.demo import _render_gallery

    entry = {
        "id": "01-xss-check",
        "title": "Check <script>alert(1)</script> at /Users/alice/work",
        "question": "Did /tmp/leak happen?",
        "kind": "positive",
        "intent": "Verify escaping <b>ok</b>",
        "recorded_outcome": {
            "hops": [{"from": "Alert:a", "edge": "FIRED_ON", "to": "Pod:p"}]
        },
        "path_subgraph_sha256": "a" * 64,
        "file": "scenarios/01-xss-check.json",
    }
    rendered = _render_gallery(
        [entry],
        {
            "scenarios/01-xss-check.json": {
                "intent": entry["intent"],
                "answer_md": "Line 1 <img src=x onerror=alert(1)>\nPath /Users/alice/secret",
            }
        },
    )
    assert "<script>alert(1)</script>" not in rendered
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
    assert "&lt;img src=x onerror=alert(1)&gt;" in rendered
    assert "/Users/alice/" not in rendered
    assert "/tmp/leak" not in rendered

    bad_entry = {**entry, "intent": "Leaked TypeError in round_tax from logs"}
    with pytest.raises(AssertionError, match="pod-log text"):
        _render_gallery([bad_entry], {"scenarios/01-xss-check.json": {"answer_md": "ok"}})


def test_gallery_note_escaped_sanitized_and_absent_without_note():
    from karto.demo import _render_gallery

    entry = {
        "id": "02-gap-check",
        "title": "Gap check",
        "question": "Where does the chain stop?",
        "kind": "partial",
        "note": "Intentional data gap: commit 40c4770 <b>missing</b> at /Users/alice/work",
        "recorded_outcome": {
            "hops": [{"from": "Pod:p", "edge": "RUNS_IMAGE", "to": "ImageTag:i"}]
        },
        "file": "scenarios/02-gap-check.json",
    }
    rendered = _render_gallery([entry], {"scenarios/02-gap-check.json": {}})
    assert '<p class="note">' in rendered
    assert "&lt;b&gt;missing&lt;/b&gt;" in rendered
    assert "<b>missing</b>" not in rendered
    assert "/Users/alice/" not in rendered

    without_note = {k: v for k, v in entry.items() if k != "note"}
    rendered_without = _render_gallery([without_note], {"scenarios/02-gap-check.json": {}})
    assert 'class="note"' not in rendered_without

    bad_entry = {**entry, "note": "Leaked TypeError in round_tax from logs"}
    with pytest.raises(AssertionError, match="pod-log text"):
        _render_gallery([bad_entry], {"scenarios/02-gap-check.json": {}})


def test_export_static_scenario_note_in_payloads(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    index_data = json.loads((syn_dir / "scenarios/index.json").read_text(encoding="utf-8"))
    gap_prefixes = {
        "02-oomkill-crashloop": "Intentional data gap: the demo GitHub data has no record of commit 40c4770",
        "05-hotfix-outside-ci": "Intentional data gap: this image was built outside CI",
    }
    for entry in index_data["scenarios"]:
        payload = json.loads((syn_dir / entry["file"]).read_text(encoding="utf-8"))
        assert payload["note"] == entry["note"]
        if entry["id"] in gap_prefixes:
            assert payload["note"].startswith(gap_prefixes[entry["id"]])
        else:
            assert payload["note"] == ""


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_replay_header_shows_scenario_note_in_browser(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    note_02 = json.loads(
        (syn_dir / "scenarios/02-oomkill-crashloop.json").read_text(encoding="utf-8")
    )["note"]

    replay_driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          for (let i = 0; i < 80; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().active) break;
            await wait(50);
          }
          const noteEl = document.getElementById('rp-note');
          const outcomeEl = document.getElementById('rp-recorded-outcome');
          const withNote = {
            scenarioId: window.__kartoReplay.getState().scenarioId,
            noteHidden: noteEl.hidden,
            noteText: noteEl.textContent,
            outcomeBeforeNote: Boolean(
              outcomeEl.compareDocumentPosition(noteEl) & Node.DOCUMENT_POSITION_FOLLOWING
            ),
          };
          await window.__kartoReplay.selectScenario('01-bad-deploy-5xx');
          for (let i = 0; i < 80; i++) {
            if (window.__kartoReplay.getState().scenarioId === '01-bad-deploy-5xx') break;
            await wait(50);
          }
          const withoutNote = {
            scenarioId: window.__kartoReplay.getState().scenarioId,
            noteHidden: noteEl.hidden,
            noteText: noteEl.textContent,
          };
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ withNote, withoutNote });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) });
          document.body.appendChild(out);
        }
      })();
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "index.html"
            target = (syn_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(syn_dir.resolve()):
                self.send_response(404)
                self.end_headers()
                return
            body = target.read_bytes()
            if rel == "replay.html":
                body = (
                    body.decode("utf-8")
                    .replace("</body>", f"<script>{replay_driver}</script></body>")
                    .encode("utf-8")
                )
            ctype = (
                "text/html; charset=utf-8"
                if rel.endswith(".html")
                else "application/javascript; charset=utf-8"
                if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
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
        base = f"http://127.0.0.1:{server.server_port}"
        result = _run_chrome(
            f"{base}/replay.html?scenario=02-oomkill-crashloop", replay_driver, tmp_path
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in result, result
    assert result["withNote"]["scenarioId"] == "02-oomkill-crashloop"
    assert result["withNote"]["noteHidden"] is False
    assert result["withNote"]["noteText"] == note_02
    assert result["withNote"]["outcomeBeforeNote"] is True
    assert result["withoutNote"]["scenarioId"] == "01-bad-deploy-5xx"
    assert result["withoutNote"]["noteHidden"] is True
    assert result["withoutNote"]["noteText"] == ""


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_gallery_responsive_theme_and_deep_link_in_browser(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    target_id = "03-gitops-promotion"

    gallery_driver = r"""
      (async () => {
        try {
          const cards = [...document.querySelectorAll('article.card')];
          const verified = cards.filter(c => c.querySelector('.badge.verified')).length;
          const unverified = cards.filter(c => c.querySelector('.badge.unverified')).length;
          const overflowLight = document.documentElement.scrollWidth > window.innerWidth;
          const themeAttr = document.documentElement.getAttribute('data-theme');
          // The three-way theme switch sits in the footer; no player toggle.
          const noToggle = !document.getElementById('toggle-theme')
            && !!document.querySelector('footer.sitefoot [role="radiogroup"]');
          const firstDetails = cards[0].querySelector('details.guide');
          firstDetails.open = true;
          const guideOpen = firstDetails.open && firstDetails.querySelector('.answer').textContent.trim().length > 0;
          const targetHref = document.querySelector('article.card[data-scenario="03-gitops-promotion"] a.open').getAttribute('href');
          const visibleIds = () => [...document.querySelectorAll('article.card[data-scenario]')]
            .filter(c => getComputedStyle(c).display !== 'none').map(c => c.dataset.scenario.slice(0, 2));
          document.querySelector('.filters button[data-filter="partial"]').click();
          const partialState = {
            hash: location.hash,
            visible: visibleIds(),
            pressed: document.querySelector('.filters button[data-filter="partial"]').getAttribute('aria-pressed'),
          };
          location.hash = '#no_path';
          await new Promise(r => setTimeout(r, 60));
          const noPathVisible = visibleIds();
          document.querySelector('.filters button[data-filter="all"]').click();
          const allVisible = visibleIds().length;
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({
            cardCount: cards.length,
            verified,
            unverified,
            overflowLight,
            themeAttr,
            guideOpen,
            targetHref,
            noToggle,
            partialState,
            noPathVisible,
            allVisible,
          });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) });
          document.body.appendChild(out);
        }
      })();
    """

    replay_driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          for (let i = 0; i < 80; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().active) break;
            await wait(50);
          }
          const st = window.__kartoReplay.getState();
          const selectVal = document.getElementById('scenario-select').value;
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ scenarioId: st.scenarioId, selectVal });
          document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre');
          out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) });
          document.body.appendChild(out);
        }
      })();
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "index.html"
            target = (syn_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(syn_dir.resolve()):
                self.send_response(404)
                self.end_headers()
                return
            body = target.read_bytes()
            if rel == "scenarios.html":
                body = (
                    body.decode("utf-8")
                    .replace("</body>", f"<script>{gallery_driver}</script></body>")
                    .encode("utf-8")
                )
            elif rel == "replay.html":
                body = (
                    body.decode("utf-8")
                    .replace("</body>", f"<script>{replay_driver}</script></body>")
                    .encode("utf-8")
                )
            ctype = (
                "text/html; charset=utf-8"
                if rel.endswith(".html")
                else "application/javascript; charset=utf-8"
                if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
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
        base = f"http://127.0.0.1:{server.server_port}"
        gal = _run_chrome(f"{base}/scenarios.html", gallery_driver, tmp_path)
        assert "error" not in gal, gal
        assert gal["cardCount"] == 10
        assert gal["verified"] == 7 and gal["unverified"] == 3
        assert gal["overflowLight"] is False
        assert gal["noToggle"] is True
        assert gal["themeAttr"] == "light"
        assert gal["guideOpen"] is True
        assert gal["targetHref"] == f"replay.html?scenario={target_id}"
        # Outcome filter: buttons drive the URL hash and hide other kinds.
        assert gal["partialState"]["hash"] == "#partial"
        assert gal["partialState"]["pressed"] == "true"
        assert gal["partialState"]["visible"] == ["02", "05", "07", "08"]
        assert gal["noPathVisible"] == ["04", "09"]
        assert gal["allVisible"] == 10

        # Deep-link over HTTP preselects target scenario in #scenario-select
        deep = _run_chrome(f"{base}/{gal['targetHref']}", replay_driver, tmp_path)
        assert "error" not in deep, deep
        assert deep["scenarioId"] == target_id
        assert deep["selectVal"] == target_id

        # Unknown ?scenario= falls back cleanly to the guided tour (scripted)
        fallback = _run_chrome(f"{base}/replay.html?scenario=does-not-exist", replay_driver, tmp_path)
        assert "error" not in fallback, fallback
        assert fallback["scenarioId"] is None
        assert fallback["selectVal"] == "__scripted__"

        # Phone width (390px) has no horizontal overflow
        phone_out = subprocess.check_output(
            [
                str(CHROME),
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                f"--user-data-dir={tempfile.mkdtemp(dir=tmp_path)}",
                "--window-size=390,844",
                "--virtual-time-budget=4000",
                "--dump-dom",
                f"{base}/scenarios.html",
            ],
            stderr=subprocess.DEVNULL,
        ).decode("utf-8", "replace")
        m = re.search(r'<pre id="browser-result">(.*?)</pre>', phone_out)
        assert m, phone_out
        phone = json.loads(html.unescape(m.group(1)))
        assert "error" not in phone, phone
        assert phone["overflowLight"] is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    # Deep-link also works over file://
    import shutil

    file_copy = tmp_path / "file_site"
    shutil.copytree(syn_dir, file_copy)
    file_deep = _run_chrome(
        f"{(file_copy / 'replay.html').as_uri()}?scenario={target_id}",
        replay_driver,
        tmp_path,
        inject_into=file_copy / "replay.html",
    )
    assert "error" not in file_deep, file_deep
    assert file_deep["scenarioId"] == target_id
    assert file_deep["selectVal"] == target_id


# -- Karto public site: landing, scenarios filter, try page, per-scenario tabs --


def test_export_static_landing_page_structure_and_links(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    landing = (syn_dir / "index.html").read_text(encoding="utf-8")
    index_data = json.loads((syn_dir / "scenarios/index.json").read_text(encoding="utf-8"))
    count = len(index_data["scenarios"])

    # v3 hero copy, sections, and CTAs.
    assert "MCP Context Graph Proxy" in landing
    assert "Every tool call," in landing and "mapped." in landing
    assert "MCP servers talk." in landing and "None connect the dots." in landing
    assert "Read. Link." in landing
    assert "Along the way" in landing
    assert "Bring your own stack." in landing
    assert "draft_mapping" in landing
    assert 'href="docs/mappings.html"' in landing
    for srv in ("GitHub", "Kubernetes", "Grafana", "Jira", "Salesforce", "Teamwork Desk", "Stripe", "Datadog"):
        assert srv in landing, srv
    assert "From an alert" in landing
    assert "Higher accuracy." in landing and "No made-up links." in landing
    assert "Where Karto fits." in landing
    assert "Pick your path." in landing
    assert "Built on Relate" in landing
    assert "Watch the graph" in landing
    assert 'href="replay.html?scenario&#61;01-bad-deploy-5xx"' in landing
    assert 'href="try.html"' in landing
    assert "Watch a replay" in landing and "Run it yourself" in landing

    # Light by default without JS (markup and hero skin); the switch runs the rest.
    assert '<html lang="en" data-theme="light">' in landing
    assert 'class="kstack sk-light"' in landing
    assert "<!--" + "HERO_" not in landing
    assert "assets/hero-light.png" in landing
    assert (syn_dir / "assets/hero-light.png").is_file()
    assert (syn_dir / "assets/how-it-works.svg").is_file()
    assert 'id="kstack"' in landing and 'id="kstack-svg"' in landing

    # Docs links take precedence on landing ("Read the evaluation", "How it works, in detail").
    assert 'href="docs/evaluation.html"' in landing
    assert 'href="docs/how-it-works.html"' in landing
    assert 'href="docs/where-karto-fits.html"' in landing
    # No evaluation numbers or forbidden general claims on the landing page.
    for forbidden in (
        "87,993",
        "71,333",
        "0.06170",
        "58.33",
        "0 invented links",
        "a few percent more cost",
        "few percent more cost",
    ):
        assert forbidden not in landing, forbidden

    # Featured cards and dynamic scenario count.
    for sid in ("01-bad-deploy-5xx", "03-gitops-promotion", "10-did-the-fix-work"):
        assert f'data-scenario="{sid}"' in landing
    assert f"See all {count} scenarios" in landing
    assert 'href="scenarios.html"' in landing

    # Get-started tiles 2 & 3 include claude mcp add with copy buttons and deep links.
    assert "claude mcp add karto" in landing
    assert "claude mcp add --transport http karto http://127.0.0.1:8000/mcp" in landing
    assert "try.html#have=docker%2Cagent&amp;want=agent-demo" in landing
    assert "try.html#have=docker%2Cagent%2Ck8s&amp;want=own-cluster" in landing
    assert 'href="https://relatedb.ai"' in landing

    # No "receipt" anywhere in user-facing copy.
    for page in ("index.html", "scenarios.html", "try.html"):
        assert "receipt" not in (syn_dir / page).read_text(encoding="utf-8").lower(), page


def test_export_static_scenarios_filter_row(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    text = (syn_dir / "scenarios.html").read_text(encoding="utf-8")
    for filter_name in ("all", "positive", "partial", "no_path"):
        assert f'data-filter="{filter_name}"' in text
    assert 'aria-label="Filter scenarios by outcome"' in text
    # Without JS every card stays visible: no card is hidden in the source.
    cards = re.findall(r'<article class="card"[^>]*>', text)
    assert len(cards) == 10
    assert all("hidden" not in card for card in cards)


def test_export_static_per_scenario_incidents_and_connections(exported_sites):
    import yaml

    syn_dir, _ = exported_sites["synthetic"]
    index_data = json.loads((syn_dir / "scenarios/index.json").read_text(encoding="utf-8"))
    entries = index_data["scenarios"]
    assert len(entries) == 10

    for entry in entries:
        sid = entry["id"]
        inc_path = syn_dir / "scenarios" / sid / "incidents.json"
        conn_path = syn_dir / "scenarios" / sid / "connections.json"
        assert inc_path.is_file(), sid
        assert conn_path.is_file(), sid
        incidents = json.loads(inc_path.read_text(encoding="utf-8"))
        connections = json.loads(conn_path.read_text(encoding="utf-8"))
        assert incidents["static"] is True and incidents["scenario"] == sid
        assert connections["static"] is True and connections["scenario"] == sid
        assert connections["mode"] == "static" and connections["editable"] is False
        payload = json.loads((syn_dir / entry["file"]).read_text(encoding="utf-8"))
        assert connections["session_id"] == payload["session_id"]
        for tile in connections["tiles"]:
            command = tile.get("command")
            if command:
                assert command[:2] == ["python", "-m"], (sid, command)
                assert not any(
                    part.startswith(("/Users/", "/home/", "/var/", "/tmp/"))
                    for part in command
                ), (sid, command)
        for run in incidents["incidents"]:
            detail_path = syn_dir / "scenarios" / sid / "incidents" / (run["run_id"] + ".json")
            assert detail_path.is_file(), (sid, run["run_id"])

    # Scenario 07's Incidents files never carry the scripted demo's question.
    scen07 = syn_dir / "scenarios" / "07-network-policy-drop"
    assert "Is pull request #42 live" not in (scen07 / "incidents.json").read_text(encoding="utf-8")
    for detail in (scen07 / "incidents").glob("*.json"):
        assert "Is pull request #42 live" not in detail.read_text(encoding="utf-8")

    # Scenario 06 lists its seeded past run, with a readable detail file.
    meta6 = yaml.safe_load(
        (ROOT / "replay" / "scenarios" / "06-seen-before-bm25" / "scenario.yaml").read_text(encoding="utf-8")
    )
    seed_id = meta6["proxy_config"]["seed_evidence_run_id"]
    inc6 = json.loads(
        (syn_dir / "scenarios" / "06-seen-before-bm25" / "incidents.json").read_text(encoding="utf-8")
    )
    runs6 = {r["run_id"]: r for r in inc6["incidents"]}
    assert seed_id in runs6
    assert runs6[seed_id]["answer_count"] >= 1
    assert runs6[seed_id]["questions"]
    seed_detail = json.loads(
        (syn_dir / "scenarios" / "06-seen-before-bm25" / "incidents" / (seed_id + ".json")).read_text(encoding="utf-8")
    )
    assert seed_detail["answers"]

    # The scripted demo keeps the root files (Q1 run) unchanged.
    root_incidents = json.loads((syn_dir / "incidents.json").read_text(encoding="utf-8"))
    assert root_incidents["incidents"][0]["questions"][0] == (
        "Is pull request #42 live, and where?"
    )

    # Scenario 10's post-action check cites the frozen recorded digest and a
    # deterministic checked_at / scope id.
    payload10 = json.loads(
        (syn_dir / "scenarios" / "10-did-the-fix-work.json").read_text(encoding="utf-8")
    )
    det10 = json.loads(
        (syn_dir / "scenarios" / "10-did-the-fix-work" / "incidents" / (payload10["session_id"] + ".json")).read_text(encoding="utf-8")
    )
    recorded_policy = [
        json.loads(line)
        for line in (ROOT / "replay" / "scenarios" / "10-did-the-fix-work" / "evidence" / "policy.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    recorded_check = next(r for r in recorded_policy if r.get("record") == "action_check")
    checks = det10["action_checks"]
    assert checks
    assert checks[0]["verification"] == "verified"
    assert checks[0]["check_sha256"] == recorded_check["check_sha256"]
    assert checks[0]["checked_at"].startswith("2026-11-24")
    assert checks[0]["scope_id"] == "scope-" + payload10["session_id"][:12]


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_landing_page_hero_theme_and_narrow_width_in_browser(exported_sites, tmp_path):
    import shutil

    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          const img = document.querySelector('.shotbox img');
          img.loading = 'eager';
          img.scrollIntoView();
          if (img.decode) { try { await img.decode(); } catch (e) {} }
          const fig = document.getElementById('kstack');
          fig.scrollIntoView();
          await wait(60);
          const agent = document.getElementById('p-agent');
          const t0Transform = agent.getAttribute('transform');
          await wait(750);
          const t1Transform = agent.getAttribute('transform');
          const result = {
            overflow: document.documentElement.scrollWidth > window.innerWidth,
            imgLoaded: img.naturalWidth > 0,
            theme: document.documentElement.getAttribute('data-theme'),
            noToggle: !document.getElementById('toggle-theme')
              && !!document.querySelector('footer.sitefoot [role="radiogroup"]'),
            skin: fig.classList.contains('sk-light'),
            featured: [...document.querySelectorAll('.cards article.card')].map(c => c.dataset.scenario),
            seeAll: document.querySelector('a.more[href="scenarios.html"]').getAttribute('href'),
            heroTimes: fig.getAttribute('data-times'),
            t0Transform,
            t1Transform,
          };
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """
    wide = _run_chrome(
        (syn_dir / "index.html").as_uri(),
        driver,
        tmp_path,
        inject_into=syn_dir / "index.html",
        use_cdp=True,
    )
    assert "error" not in wide, wide
    assert wide["overflow"] is False
    assert wide["imgLoaded"] is True
    assert wide["theme"] == "light"
    assert wide["noToggle"] is True
    assert wide["skin"] is True
    assert wide["featured"] == ["01-bad-deploy-5xx", "03-gitops-promotion", "10-did-the-fix-work"]
    assert wide["seeAll"] == "scenarios.html"
    assert wide["heroTimes"], "hero animation did not initialize"
    assert wide["t0Transform"] != wide["t1Transform"], "hero animation did not advance"

    # Reduced motion: show finished static frame with no loop.
    rm_site = tmp_path / "rm_site"
    shutil.copytree(syn_dir, rm_site)
    rm_index = rm_site / "index.html"
    rm_index.write_text(
        rm_index.read_text(encoding="utf-8").replace(
            "<head>",
            "<head><script>window.matchMedia=function(q){return{matches:q.indexOf('prefers-reduced-motion')>=0,media:q,addListener:function(){},removeListener:function(){},addEventListener:function(){},removeEventListener:function(){}};};</script>",
            1,
        ),
        encoding="utf-8",
    )
    rm_driver = r"""
      (async () => {
        try {
          const fig = document.getElementById('kstack');
          const result = {
            heroTimes: fig.getAttribute('data-times'),
            litNodes: document.querySelectorAll('#gnodes .c.h').length,
            agentTransform: document.getElementById('p-agent').getAttribute('transform'),
            edgeOffsets: [...document.querySelectorAll('#glines .gl')].map(el => getComputedStyle(el).strokeDashoffset),
            caption: document.querySelector('#kstack .ks-st').textContent,
          };
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """
    rm_res = _run_chrome(rm_index.as_uri(), rm_driver, tmp_path, inject_into=rm_index)
    assert "error" not in rm_res, rm_res
    assert rm_res["heroTimes"] is None
    assert rm_res["litNodes"] == 12
    assert rm_res["agentTransform"] is None
    assert all(off in ("0", "0px") for off in rm_res["edgeOffsets"])
    assert "sha256" in rm_res["caption"]

    # Loop: drive requestAnimationFrame with a fake clock past one full cycle
    # (TOT) and check the hero starts its sequence again instead of stopping.
    loop_site = tmp_path / "loop_site"
    shutil.copytree(syn_dir, loop_site)
    loop_index = loop_site / "index.html"
    fake_raf = (
        "<script>(function(){var q=new Map(),id=0,now=0;"
        "window.requestAnimationFrame=function(cb){id+=1;q.set(id,cb);return id;};"
        "window.cancelAnimationFrame=function(i){q.delete(i);};"
        "window.__step=function(n){for(var i=0;i<n;i++){var cbs=[...q.values()];q.clear();"
        "now+=100;cbs.forEach(function(cb){cb(now);});}};})();</script>"
    )
    loop_index.write_text(
        loop_index.read_text(encoding="utf-8").replace("<head>", "<head>" + fake_raf, 1),
        encoding="utf-8",
    )
    loop_driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          const fig = document.getElementById('kstack');
          fig.scrollIntoView();
          await wait(300);
          const cap = () => document.querySelector('#kstack .ks-st').textContent;
          const tot = parseFloat(fig.getAttribute('data-times').split(' ').pop());
          window.__step(3);
          const start = cap();
          const cycle = Math.ceil(tot * 10);
          window.__step(cycle - 5);
          const end = cap();
          window.__step(5);
          const again = cap();
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ tot, start, end, again }); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """
    loop_res = _run_chrome(loop_index.as_uri(), loop_driver, tmp_path, inject_into=loop_index)
    assert "error" not in loop_res, loop_res
    assert loop_res["tot"] > 1
    assert loop_res["end"] != loop_res["start"], loop_res
    assert loop_res["again"] == loop_res["start"], loop_res

    narrow_driver = r"""
      (async () => {
        try {
          const img = document.querySelector('.shotbox img');
          img.loading = 'eager';
          img.scrollIntoView();
          if (img.decode) { try { await img.decode(); } catch (e) {} }
          const result = {
            innerWidth: window.innerWidth,
            overflow: document.documentElement.scrollWidth > document.documentElement.clientWidth,
            imgLoaded: img.naturalWidth > 0,
          };
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """
    narrow = _run_chrome(
        (syn_dir / "index.html").as_uri(), narrow_driver, tmp_path,
        inject_into=syn_dir / "index.html", width=390,
    )
    assert "error" not in narrow, narrow
    assert narrow["innerWidth"] == 390
    assert narrow["overflow"] is False
    assert narrow["imgLoaded"] is True


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_replay_guided_tour_default_and_next_scenario_link_in_browser(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        try {
          for (let i = 0; i < 80; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().loadedIndex) break;
            await wait(50);
          }
          await wait(250);
          const st0 = window.__kartoReplay.getState();
          const guided = {
            active: st0.active,
            selectVal: document.getElementById('scenario-select').value,
            stepsVisible: !document.getElementById('step-controls').hidden,
            search: location.search,
          };
          const sel = document.getElementById('scenario-select');
          sel.value = '01-bad-deploy-5xx';
          sel.dispatchEvent(new Event('change'));
          for (let i = 0; i < 80; i++) {
            if (window.__kartoReplay.getState().scenarioId === '01-bad-deploy-5xx') break;
            await wait(50);
          }
          const st = window.__kartoReplay.getState();
          window.__kartoReplay.goToFrame(st.frameCount - 1);
          await wait(200);
          const finalMetaRemoved = document.getElementById('rp-final-meta') === null
            && document.querySelector('.rp-next-scenario') === null;
          const sw = document.querySelector('header.site [role="radiogroup"]');
          const radios = [...sw.querySelectorAll('[role="radio"]')];
          const switchBefore = {
            role: sw.getAttribute('role'),
            labels: radios.map(r => r.getAttribute('aria-label')),
            checked: radios.map(r => r.getAttribute('aria-checked')),
          };
          const accent = () => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim();
          const lightAccent = accent();
          sw.querySelector('[data-theme-set="dark"]').click();
          const switchAfter = {
            checked: radios.map(r => r.getAttribute('aria-checked')),
            theme: document.documentElement.getAttribute('data-theme'),
          };
          radios[2].focus();
          radios[2].dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }));
          const afterArrow = { theme: document.documentElement.getAttribute('data-theme'), focused: document.activeElement.getAttribute('data-theme-set') };
          sw.querySelector('[data-theme-set="neo"]').click();
          const neo = { theme: document.documentElement.getAttribute('data-theme'), accent: accent(), lightAccent,
            nodes: document.querySelectorAll('#session-view .node').length };
          sw.querySelector('[data-theme-set="light"]').click();
          const result = {
            guided,
            searchAfterSelect: location.search,
            finalMetaRemoved,
            switchBefore, switchAfter, afterArrow, neo,
            footer: !!document.querySelector('footer.sitefoot a[href$="/LICENSE"]')
              && !document.querySelector('footer.sitefoot [role="radiogroup"]'),
          };
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "replay.html"
            target = (syn_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(syn_dir.resolve()):
                self.send_response(404)
                self.end_headers()
                return
            body = target.read_bytes()
            if rel == "replay.html":
                body = body.decode("utf-8").replace("</body>", f"<script>{driver}</script></body>").encode("utf-8")
            ctype = (
                "text/html; charset=utf-8" if rel.endswith(".html")
                else "application/javascript; charset=utf-8" if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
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
        res = _run_chrome(f"http://127.0.0.1:{server.server_port}/replay.html", driver, tmp_path)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in res, res
    # No ?scenario= means the guided tour (scripted demo), not a recorded run.
    assert res["guided"]["active"] is False
    assert res["guided"]["selectVal"] == "__scripted__"
    assert res["guided"]["stepsVisible"] is True
    assert res["guided"]["search"] == ""
    # Selecting a scenario keeps the URL shareable.
    assert res["searchAfterSelect"] == "?scenario=01-bad-deploy-5xx"
    assert res["finalMetaRemoved"] is True
    # The theme control is an accessible light / dark / Neo4j radio group.
    assert res["switchBefore"] == {
        "role": "radiogroup",
        "labels": ["Light theme", "Dark theme", "Neo4j theme"],
        "checked": ["true", "false", "false"],
    }
    assert res["switchAfter"] == {"checked": ["false", "true", "false"], "theme": "dark"}
    # Arrow keys wrap: from Neo4j, right goes back to light and moves focus.
    assert res["afterArrow"] == {"theme": "light", "focused": "light"}
    # Neo4j mode keeps the light player with a teal accent; the graph stays drawn.
    assert res["neo"]["theme"] == "neo" and res["neo"]["accent"] == "#0a6190"
    assert res["neo"]["lightAccent"] != "#0a6190" and res["neo"]["nodes"] > 0
    # The slim footer is there; the player keeps its switch in the header only.
    assert res["footer"] is True


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_scenario_incidents_and_connections_tabs_use_per_scenario_files(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      const listText = () => document.getElementById('incident-list').textContent;
      const tileStates = () => [...document.querySelectorAll('#connections-view .tiles .tile')]
        .filter(t => !t.classList.contains('connection-mode') && !t.classList.contains('add'))
        .map(t => ({
          name: t.querySelector('h3') ? t.querySelector('h3').textContent : '',
          state: t.querySelector('.state') ? t.querySelector('.state').textContent : '',
        }));
      const hubbleState = () => {
        const tile = tileStates().find(t => t.name === 'hubble');
        return tile ? tile.state : null;
      };
      (async () => {
        try {
          for (let i = 0; i < 100; i++) {
            if (document.querySelectorAll('#incident-list button').length >= 2) break;
            await wait(50);
          }
          const scenarioRuns = [...document.querySelectorAll('#incident-list button')].map(b => b.textContent);
          const seededBtn = [...document.querySelectorAll('#incident-list button')]
            .find(b => b.textContent.includes('payments'));
          seededBtn.click();
          for (let i = 0; i < 80; i++) {
            if (document.querySelectorAll('#incident-answers button').length >= 1) break;
            await wait(50);
          }
          const seededAnswers = document.querySelectorAll('#incident-answers button').length;

          // Guided tour restores the scripted demo's root incidents (Q1).
          const sel = document.getElementById('scenario-select');
          sel.value = '__scripted__';
          sel.dispatchEvent(new Event('change'));
          for (let i = 0; i < 100; i++) {
            if (listText().includes('Is pull request #42 live')) break;
            await wait(50);
          }
          const scriptedHasQ1 = listText().includes('Is pull request #42 live');

          // Connections: scenario 07 wires the hubble stub; the scripted demo
          // leaves that tile off.
          sel.value = '07-network-policy-drop';
          sel.dispatchEvent(new Event('change'));
          location.hash = '#connections';
          for (let i = 0; i < 100; i++) {
            if (hubbleState() && hubbleState().startsWith('on')) break;
            await wait(50);
          }
          const scenarioHubble = hubbleState();
          sel.value = '__scripted__';
          sel.dispatchEvent(new Event('change'));
          for (let i = 0; i < 100; i++) {
            if (hubbleState() === 'off') break;
            await wait(50);
          }
          const scriptedHubble = hubbleState();

          const result = { scenarioRuns, seededAnswers, scriptedHasQ1, scenarioHubble, scriptedHubble };
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result';
          out.textContent = JSON.stringify({ error: String(e) }); document.body.appendChild(out);
        }
      })();
    """

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "replay.html"
            target = (syn_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(syn_dir.resolve()):
                self.send_response(404)
                self.end_headers()
                return
            body = target.read_bytes()
            if rel == "replay.html":
                body = body.decode("utf-8").replace("</body>", f"<script>{driver}</script></body>").encode("utf-8")
            ctype = (
                "text/html; charset=utf-8" if rel.endswith(".html")
                else "application/javascript; charset=utf-8" if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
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
            f"http://127.0.0.1:{server.server_port}/replay.html?scenario=06-seen-before-bm25#incidents",
            driver,
            tmp_path,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    assert "error" not in res, res
    joined = " ".join(res["scenarioRuns"])
    assert "Why does payments in shop keep restarting?" in joined
    assert "Is pull request #42 live" not in joined
    assert res["seededAnswers"] >= 1
    assert res["scriptedHasQ1"] is True
    assert res["scenarioHubble"].startswith("on"), res
    assert res["scriptedHubble"] == "off", res


# -- Codex review fixes: rendered filter, scenario tab failures/staleness, theme --


@contextlib.contextmanager
def _review_site_server(syn_dir, driver=None, fail=(), delay=None, hold=()):
    """Serve an export; optionally inject a driver, 404/delay/hold paths.

    Held paths block their response until the browser fetches ``/__release__``;
    ``/__captured__`` reports whether a held request has arrived. This lets a
    test keep an old scenario response in flight across a selection change.
    """
    captured = threading.Event()
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def _json(self, obj):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            rel = self.path.lstrip("/").split("?", 1)[0] or "replay.html"
            if rel == "__captured__":
                self._json({"captured": captured.is_set()})
                return
            if rel == "__release__":
                release.set()
                self._json({"released": True})
                return
            if rel in fail:
                self.send_response(404)
                self.end_headers()
                return
            if delay and rel in delay:
                time.sleep(delay[rel])
            if rel in hold:
                captured.set()
                release.wait(timeout=60)
            target = (syn_dir / rel).resolve()
            if not target.is_file() or not target.is_relative_to(syn_dir.resolve()):
                self.send_response(404)
                self.end_headers()
                return
            body = target.read_bytes()
            if driver and rel.endswith(".html"):
                body = (
                    body.decode("utf-8")
                    .replace("</body>", f"<script>{driver}</script></body>")
                    .encode("utf-8")
                )
            ctype = (
                "text/html; charset=utf-8" if rel.endswith(".html")
                else "application/javascript; charset=utf-8" if rel.endswith(".js")
                else "application/json; charset=utf-8"
            )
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
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_scenarios_filter_hash_renders_only_matching_cards(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      (async () => {
        const wait = ms => new Promise(r => setTimeout(r, ms));
        const rendered = () => [...document.querySelectorAll('article.card[data-scenario]')]
          .filter(c => getComputedStyle(c).display !== 'none')
          .map(c => c.dataset.scenario.slice(0, 2));
        for (let i = 0; i < 60; i++) {
          if (document.querySelectorAll('article.card').length === 10) break;
          await wait(50);
        }
        const positive = rendered();
        location.hash = '#no_path';
        await wait(80);
        const noPath = rendered();
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({ positive, noPath });
        document.body.appendChild(out);
      })();
    """
    with _review_site_server(syn_dir, driver=driver) as base:
        res = _run_chrome(f"{base}/scenarios.html#positive", driver, tmp_path)
    assert "error" not in res, res
    # Rendered visibility, not just the hidden property: .card sets display:flex.
    assert res["positive"] == ["01", "03", "06", "10"]
    assert res["noPath"] == ["04", "09"]


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_scenario_connections_failure_shows_error_not_defaults(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      (async () => {
        const wait = ms => new Promise(r => setTimeout(r, ms));
        for (let i = 0; i < 100; i++) {
          if (document.getElementById('conn-msg').textContent.includes('unavailable for scenario')) break;
          await wait(50);
        }
        const tileNames = () => [...document.querySelectorAll('#connections-view .tiles .tile')]
          .filter(t => !t.classList.contains('connection-mode') && !t.classList.contains('add'))
          .map(t => t.querySelector('h3').textContent);
        const failed = {
          msg: document.getElementById('conn-msg').textContent,
          tiles: tileNames(),
          applyDisabled: document.getElementById('apply-btn').disabled,
          newDisabled: document.getElementById('new-session-btn').disabled,
        };
        // Recovery: a successful load for another scenario must clear the error.
        const sel = document.getElementById('scenario-select');
        sel.value = '01-bad-deploy-5xx';
        sel.dispatchEvent(new Event('change'));
        for (let i = 0; i < 100; i++) {
          if (tileNames().length > 0) break;
          await wait(50);
        }
        await wait(150);
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({
          failed,
          recovered: {
            msg: document.getElementById('conn-msg').textContent,
            msgIsErr: document.getElementById('conn-msg').className.includes('err'),
            tiles: tileNames(),
          },
        });
        document.body.appendChild(out);
      })();
    """
    with _review_site_server(
        syn_dir, driver=driver,
        fail=("scenarios/07-network-policy-drop/connections.json",),
    ) as base:
        res = _run_chrome(
            f"{base}/replay.html?scenario=07-network-policy-drop#connections", driver, tmp_path
        )
    assert "error" not in res, res
    assert "07-network-policy-drop" in res["failed"]["msg"]
    # No synthesized scripted-demo tiles for a failed scenario request.
    assert res["failed"]["tiles"] == []
    assert res["failed"]["applyDisabled"] is True and res["failed"]["newDisabled"] is True
    # A later successful load clears the stale error and shows real tiles.
    assert res["recovered"]["tiles"], res
    assert "07-network-policy-drop" not in res["recovered"]["msg"]
    assert res["recovered"]["msgIsErr"] is False


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_incident_detail_resets_when_scenario_changes(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      (async () => {
        const wait = ms => new Promise(r => setTimeout(r, ms));
        for (let i = 0; i < 100; i++) {
          if (document.querySelectorAll('#incident-list button').length >= 2) break;
          await wait(50);
        }
        const seeded = [...document.querySelectorAll('#incident-list button')]
          .find(b => b.textContent.includes('payments'));
        seeded.click();
        for (let i = 0; i < 80; i++) {
          if (!document.getElementById('incident-detail').hidden) break;
          await wait(50);
        }
        const before = document.getElementById('incident-detail').textContent;
        const sel = document.getElementById('scenario-select');
        sel.value = '07-network-policy-drop';
        sel.dispatchEvent(new Event('change'));
        for (let i = 0; i < 100; i++) {
          const st = window.__kartoReplay.getState();
          if (st.scenarioId === '07-network-policy-drop'
              && document.querySelectorAll('#incident-list button').length === 1) break;
          await wait(50);
        }
        await wait(150);
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({
          beforeHasPayments: before.includes('payments'),
          detailHidden: document.getElementById('incident-detail').hidden,
          answerHidden: document.getElementById('incident-answer').hidden,
          listText: document.getElementById('incident-list').textContent,
        });
        document.body.appendChild(out);
      })();
    """
    with _review_site_server(syn_dir, driver=driver) as base:
        res = _run_chrome(
            f"{base}/replay.html?scenario=06-seen-before-bm25#incidents", driver, tmp_path
        )
    assert "error" not in res, res
    assert res["beforeHasPayments"] is True
    assert res["detailHidden"] is True and res["answerHidden"] is True
    assert "payments" not in res["listText"]


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_incident_list_failure_clears_stale_runs(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      (async () => {
        const wait = ms => new Promise(r => setTimeout(r, ms));
        for (let i = 0; i < 100; i++) {
          if (document.getElementById('incident-list').textContent.includes('Is pull request #42 live')) break;
          await wait(50);
        }
        const sel = document.getElementById('scenario-select');
        sel.value = '07-network-policy-drop';
        sel.dispatchEvent(new Event('change'));
        for (let i = 0; i < 100; i++) {
          if (document.getElementById('incidents-status').textContent.includes('unavailable')) break;
          await wait(50);
        }
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({
          listText: document.getElementById('incident-list').textContent,
          status: document.getElementById('incidents-status').textContent,
        });
        document.body.appendChild(out);
      })();
    """
    with _review_site_server(
        syn_dir, driver=driver,
        fail=("scenarios/07-network-policy-drop/incidents.json",),
    ) as base:
        res = _run_chrome(f"{base}/replay.html#incidents", driver, tmp_path)
    assert "error" not in res, res
    assert res["listText"] == ""
    assert "Is pull request #42 live" not in res["status"]
    assert "unavailable" in res["status"]


# Held-response race: the server keeps scenario 07's Connections response in
# flight until the driver releases it, so the guided tour is guaranteed to
# render first. Shared with the old-player regression proof.
_STALE_CONNECTIONS_DRIVER = r"""
  (async () => {
    const wait = ms => new Promise(r => setTimeout(r, ms));
    // Chrome's virtual time pauses while a fetch is pending, so timer waits
    // would deadlock against the held response: tick with real fetches instead.
    const tick = () => fetch('/__captured__').then(r => r.json());
    const hubble = () => {
      const tile = [...document.querySelectorAll('#connections-view .tiles .tile')]
        .find(t => t.querySelector('h3') && t.querySelector('h3').textContent === 'hubble');
      return tile && tile.querySelector('.state') ? tile.querySelector('.state').textContent : null;
    };
    // Wait until the server has captured (and is holding) scenario 07's request.
    let captured = false;
    for (let i = 0; i < 200; i++) {
      const j = await tick();
      if (j.captured) { captured = true; break; }
    }
    const sel = document.getElementById('scenario-select');
    for (let i = 0; i < 200; i++) {
      if (sel.options.length >= 2) break;
      await tick();
    }
    sel.value = '__scripted__';
    sel.dispatchEvent(new Event('change'));
    for (let i = 0; i < 200; i++) {
      if (hubble() === 'off') break;
      await tick();
    }
    const guidedOff = hubble();
    // Only now release the old scenario's response.
    await fetch('/__release__');
    await wait(700);
    const out = document.createElement('pre'); out.id = 'browser-result';
    out.textContent = JSON.stringify({
      captured,
      guidedOff,
      hubble: hubble(),
      selectVal: sel.value,
    });
    document.body.appendChild(out);
  })();
"""


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_connections_stale_response_does_not_overwrite_selection(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    with _review_site_server(
        syn_dir, driver=_STALE_CONNECTIONS_DRIVER,
        hold=("scenarios/07-network-policy-drop/connections.json",),
    ) as base:
        res = _run_chrome(
            f"{base}/replay.html?scenario=07-network-policy-drop#connections",
            _STALE_CONNECTIONS_DRIVER,
            tmp_path,
        )
    assert "error" not in res, res
    # The race was exercised: 07's response was held, the guided tour rendered.
    assert res["captured"] is True
    assert res["guidedOff"] == "off"
    assert res["selectVal"] == "__scripted__"
    # Releasing the stale response must not overwrite the guided tour.
    assert res["hubble"] == "off"


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_theme_switch_toggles_with_blocked_storage(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      (async () => {
        const wait = ms => new Promise(r => setTimeout(r, ms));
        Object.defineProperty(window, 'localStorage', {
          configurable: true,
          get() { throw new Error('storage blocked'); },
        });
        const theme = () => document.documentElement.getAttribute('data-theme');
        const t0 = theme();
        const other = t0 === 'dark' ? 'neo' : 'dark';
        const btn = document.querySelector(`[data-theme-set="${other}"]`);
        btn.click(); await wait(60);
        const t1 = theme();
        const c1 = btn.getAttribute('aria-checked');
        document.querySelector(`[data-theme-set="${t0}"]`).click(); await wait(60);
        const t2 = theme();
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({ t0, t1, t2, c1 });
        document.body.appendChild(out);
      })();
    """
    for page in ("replay.html", "index.html", "scenarios.html", "try.html", "docs/index.html"):
        with _review_site_server(syn_dir, driver=driver) as base:
            res = _run_chrome(f"{base}/{page}", driver, tmp_path)
        assert "error" not in res, (page, res)
        assert res["t1"] != res["t0"], (page, res)
        assert res["t2"] == res["t0"], (page, res)
        assert res["c1"] == "true", (page, res)


def test_export_static_docs_pages(exported_sites):
    from karto.site_docs import DOCS_NAV

    syn_dir, _ = exported_sites["synthetic"]
    for section, slug, _md_name, title in DOCS_NAV:
        page = syn_dir / "docs" / slug
        assert page.is_file(), f"missing docs/{slug}"
        text = page.read_text(encoding="utf-8")
        assert f"<title>{html.escape(title)} — Karto docs</title>" in text
        assert f'<p class="docs-eyebrow">{html.escape(section)}</p>' in text
        assert '<nav class="docs-side" aria-label="Documentation">' in text
        assert f'<a href="{slug}" aria-current="page">' in text
        assert '<select id="docs-page-select"' in text
        assert f'<option value="{slug}" selected>' in text
        assert "receipt" not in text.lower(), slug

    # Page-specific content checks against source docs.
    quickstart = (syn_dir / "docs/index.html").read_text(encoding="utf-8")
    assert "claude mcp add karto" in quickstart
    assert "claude mcp add --transport http karto http://127.0.0.1:8000/mcp" in quickstart
    assert '<button type="button" class="copy">copy</button>' in quickstart

    how = (syn_dir / "docs/how-it-works.html").read_text(encoding="utf-8")
    assert 'src="../assets/how-it-works.svg"' in how

    eval_page = (syn_dir / "docs/evaluation.html").read_text(encoding="utf-8")
    assert "10 / 10" in eval_page and "1 / 1" in eval_page
    assert (
        'href="https://github.com/alterminder/karto/blob/main/docs/research/evaluation-log.md"'
        in eval_page
    )
    assert "not zero invented links" in eval_page.lower()
    assert "not a uniform" not in eval_page.lower() or "depends on the model" in eval_page.lower()


def test_export_static_shared_header_every_page(exported_sites):
    from karto.site_docs import DOCS_NAV

    syn_dir, _ = exported_sites["synthetic"]
    pages: list[tuple[Path, str, str | None]] = [
        (Path("index.html"), "", "home"),
        (Path("scenarios.html"), "", "scenarios"),
        (Path("try.html"), "", "try"),
        (Path("replay.html"), "", None),
        *((Path("docs") / slug, "../", "docs") for _sec, slug, _md, _title in DOCS_NAV),
    ]
    for rel, prefix, active in pages:
        text = (syn_dir / rel).read_text(encoding="utf-8")
        header_m = re.search(r'<header class="site">.*?</header>', text, re.S)
        assert header_m, f"missing <header class=\"site\"> on {rel}"
        hdr = header_m.group(0)
        assert 'id="karto-logo-m"' in hdr, rel
        assert f'href="{prefix}index.html"' in hdr, rel
        assert f'href="{prefix}scenarios.html"' in hdr, rel
        assert f'href="{prefix}docs/index.html"' in hdr, rel
        assert f'href="{prefix}try.html"' in hdr, rel
        assert "https://github.com/alterminder/karto" in hdr, rel
        gh_m = re.search(r'<a class="gh"[^>]*>(.*?)</a>', hdr, re.S)
        assert gh_m and "GitHub" not in gh_m.group(1), f"GitHub link has visible text on {rel}"

        if active == "home":
            assert 'class="wordmark" href="index.html" aria-current="page"' in hdr, rel
        elif active == "scenarios":
            assert 'href="scenarios.html" aria-current="page"' in hdr, rel
        elif active == "try":
            assert 'href="try.html" aria-current="page"' in hdr, rel
        elif active == "docs":
            assert f'href="{prefix}docs/index.html" aria-current="page"' in hdr, rel
        else:
            assert "aria-current" not in hdr, rel

        # The three-way theme switch sits in the header right after the GitHub
        # icon on every page, and again in the slim footer everywhere but the
        # player. The sun/moon toggle is gone.
        assert 'id="toggle-theme"' not in text, rel
        assert text.count('role="radiogroup" aria-label="Colour theme"') == 1, rel
        assert text.count(THEME_SWITCH_HTML) == 1, rel
        assert re.search(r'<a class="gh"[^>]*>.*?</a>\s*(?:<!--.*?-->\s*)?' + re.escape(THEME_SWITCH_HTML), hdr, re.S), rel
        assert text.count('<footer class="sitefoot">') == 1, rel
        assert "/blob/main/LICENSE" in text and "© 2026 Karto" in text, rel
        assert THEME_BOOT_JS in text, rel
        footer_copies = text.count('role="radiogroup" aria-label="Colour theme (footer)"')
        assert footer_copies == (0 if rel == Path("replay.html") else 1), rel


def test_export_static_all_internal_links_resolve(exported_sites):
    from html.parser import HTMLParser
    from urllib.parse import urlsplit

    class LinkParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.refs: list[str] = []

        def handle_starttag(self, tag, attrs):
            attrs_d = dict(attrs)
            for key in ("href", "src", "srcset"):
                value = attrs_d.get(key)
                if value:
                    self.refs.append(value)

    syn_dir, _ = exported_sites["synthetic"]
    html_files = [
        p
        for p in sorted(syn_dir.rglob("*.html"))
        if p.parent.name != "relate-viewer" and p.name != "relate-viewer.html"
    ]
    assert len(html_files) >= 13
    for html_file in html_files:
        parser = LinkParser()
        parser.feed(html_file.read_text(encoding="utf-8"))
        assert parser.refs, html_file
        for ref in parser.refs:
            if ref.startswith(("http://", "https://", "#", "mailto:", "data:")):
                continue
            path_part = urlsplit(ref).path
            if not path_part:
                continue
            target = (html_file.parent / path_part).resolve()
            assert target.is_relative_to(syn_dir.resolve()), (html_file, ref)
            assert target.is_file(), f"{html_file.relative_to(syn_dir)}: unresolved link {ref}"





@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_landing_theme_switch_swaps_hero_skin_and_persists(exported_sites, tmp_path):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      (async () => {
        const out = o => { const p = document.createElement('pre'); p.id = 'browser-result';
          p.textContent = JSON.stringify(o); document.body.appendChild(p); };
        try {
          const d = document.documentElement, fig = document.getElementById('kstack');
          const hero = () => getComputedStyle(document.querySelector('.hanim')).backgroundColor;
          const lum = c => { const [r, g, b] = c.match(/[\d.]+/g).slice(0, 3).map(v => {
            v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
            return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
          const labContrast = () => { const bg = lum(getComputedStyle(document.body).backgroundColor);
            return Math.min(...[...document.querySelectorAll('.stp-lab')].map(l => {
              const fg = lum(getComputedStyle(l).color);
              return (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05); })); };
          const shot = () => [...document.querySelectorAll('.shotbox img')]
            .filter(i => getComputedStyle(i).display !== 'none').map(i => i.getAttribute('src'));
          const checked = (where = 'footer.sitefoot') => [...document.querySelectorAll(`${where} [role="radio"]`)]
            .filter(b => b.getAttribute('aria-checked') === 'true').map(b => b.dataset.themeSet);
          const tabbable = where => [...document.querySelectorAll(`${where} [role="radio"]`)]
            .filter(b => b.tabIndex === 0).map(b => b.dataset.themeSet);
          const before = sessionStorage.getItem('first');
          if (!before) {
            const first = { theme: d.dataset.theme, skin: fig.className, hero: hero(), shot: shot(), lab: labContrast(), visible:
              getComputedStyle(document.querySelector('footer.sitefoot .tsw')).display !== 'none' };
            document.querySelector('footer.sitefoot [data-theme-set="neo"]').click();
            first.neo = { theme: d.dataset.theme, skin: fig.className, hero: hero(), checked: checked(), shot: shot(), lab: labContrast(),
              stored: localStorage.getItem('karto-color-scheme') };
            document.querySelector('footer.sitefoot [data-theme-set="dark"]').click();
            first.dark = { theme: d.dataset.theme, skin: fig.className, hero: hero(), checked: checked(), shot: shot(), lab: labContrast(),
              bg: getComputedStyle(document.body).backgroundColor, header: checked('header.site') };
            // The header copy drives the same state; the footer copy follows.
            const hsw = document.querySelector('header.site .tsw-h');
            document.querySelector('header.site [data-theme-set="neo"]').click();
            first.header = { theme: d.dataset.theme, skin: fig.className, hero: hero(), footer: checked(), own: checked('header.site'),
              footerTab: tabbable('footer.sitefoot'), visible: getComputedStyle(hsw).display !== 'none',
              label: hsw.getAttribute('aria-label'),
              footerLabel: document.querySelector('footer.sitefoot .tsw').getAttribute('aria-label'),
              afterGh: hsw.previousElementSibling.classList.contains('gh') };
            document.querySelector('header.site [data-theme-set="dark"]').click();
            sessionStorage.setItem('first', JSON.stringify(first));
            location.reload();
            return;
          }
          out({ first: JSON.parse(before), reloaded: { theme: d.dataset.theme, skin: fig.className, checked: checked(), shot: shot() } });
        } catch (e) { out({ error: String(e) }); }
      })();
    """
    with _review_site_server(syn_dir, driver=driver) as base:
        res = _run_chrome(f"{base}/index.html?t=9", driver, tmp_path, use_cdp=True)
    assert "error" not in res, res
    first = res["first"]
    assert first["theme"] == "light" and "sk-light" in first["skin"] and first["visible"]
    assert first["hero"] == "rgb(245, 245, 245)"
    assert first["neo"]["theme"] == "neo" and "sk-neo" in first["neo"]["skin"]
    assert "sk-light" not in first["neo"]["skin"]
    assert first["neo"]["hero"] == "rgb(245, 247, 250)"
    assert first["neo"]["checked"] == ["neo"] and first["neo"]["stored"] == "neo"
    assert first["dark"]["theme"] == "dark" and "sk-dark" in first["dark"]["skin"]
    assert first["dark"]["hero"] == "rgb(12, 13, 15)" and first["dark"]["bg"] == "rgb(5, 5, 5)"
    assert first["dark"]["checked"] == ["dark"] and first["dark"]["header"] == ["dark"]
    hdr = first["header"]
    assert hdr["visible"] and hdr["afterGh"]
    assert hdr["label"] == "Colour theme" and hdr["footerLabel"] == "Colour theme (footer)"
    assert hdr["theme"] == "neo" and "sk-neo" in hdr["skin"] and hdr["hero"] == "rgb(245, 247, 250)"
    assert hdr["own"] == ["neo"] and hdr["footer"] == ["neo"] and hdr["footerTab"] == ["neo"]
    # The choice survives a reload, hero skin included.
    assert res["reloaded"]["theme"] == "dark" and "sk-dark" in res["reloaded"]["skin"]
    assert res["reloaded"]["checked"] == ["dark"]
    # Numbered step labels are small text: at least 4.5:1 in every theme.
    for state in (first, first["neo"], first["dark"]):
        assert state["lab"] >= 4.5, state
    # The player screenshot follows the theme: dark only for Dark.
    assert first["shot"] == ["assets/hero-light.png"]
    assert first["neo"]["shot"] == ["assets/hero-light.png"]
    assert first["dark"]["shot"] == ["assets/hero-dark.png"]
    assert res["reloaded"]["shot"] == ["assets/hero-dark.png"]


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize("theme", ["light", "dark", "neo"])
def test_player_works_in_each_theme(exported_sites, tmp_path, theme):
    syn_dir, _ = exported_sites["synthetic"]
    driver = r"""
      const wait = ms => new Promise(r => setTimeout(r, ms));
      (async () => {
        const out = o => { const p = document.createElement('pre'); p.id = 'browser-result';
          p.textContent = JSON.stringify(o); document.body.appendChild(p); };
        try {
          if (!sessionStorage.getItem('set')) {
            sessionStorage.setItem('set', '1');
            localStorage.setItem('karto-color-scheme', '__THEME__');
            location.reload();
            return;
          }
          for (let i = 0; i < 80; i++) {
            if (window.__kartoReplay && window.__kartoReplay.getState().active) break;
            await wait(50);
          }
          const st = window.__kartoReplay.getState();
          window.__kartoReplay.goToFrame(st.frameCount - 1);
          await wait(250);
          out({
            theme: document.documentElement.dataset.theme,
            checked: document.querySelector('header.site [aria-checked="true"]').dataset.themeSet,
            frames: st.frameCount,
            nodes: document.querySelectorAll('#session-view .node').length,
            accent: getComputedStyle(document.documentElement).getPropertyValue('--accent').trim(),
            bg: getComputedStyle(document.body).backgroundColor,
            overflow: document.documentElement.scrollWidth > window.innerWidth,
          });
        } catch (e) { out({ error: String(e) }); }
      })();
    """.replace("__THEME__", theme)
    with _review_site_server(syn_dir, driver=driver) as base:
        res = _run_chrome(f"{base}/replay.html?scenario=01-bad-deploy-5xx", driver, tmp_path, use_cdp=True)
    assert "error" not in res, res
    assert res["theme"] == theme and res["checked"] == theme
    assert res["frames"] > 1 and res["nodes"] > 0 and res["overflow"] is False
    assert res["bg"] == ("rgb(5, 5, 5)" if theme == "dark" else "rgb(247, 247, 245)")
    if theme == "neo":
        assert res["accent"] == "#0a6190"
    else:
        assert res["accent"] != "#0a6190"


def test_player_theme_switch_matches_site_copy():
    """viewer_page.html is served live too, so it carries copies of the shared
    switch markup, script and CSS; they must stay identical to site_v3."""
    from karto.site_v3 import SITE_CHROME_CSS, THEME_SWITCH_JS, render_footer
    from karto.viewer import PAGE_PATH

    page = PAGE_PATH.read_text(encoding="utf-8")
    for part in (THEME_BOOT_JS, THEME_SWITCH_HTML, THEME_SWITCH_JS, SITE_CHROME_CSS,
                 render_footer(switch=False)):
        assert page.count(part) == 1, part[:60]


def test_landing_layout_lists(exported_sites):
    syn_dir, _ = exported_sites["synthetic"]
    landing = (syn_dir / "index.html").read_text(encoding="utf-8")
    # Get started: three list rows, the title is the row's link, commands kept.
    picks = re.search(r'<ul class="picks">(.*?)</ul>', landing, re.S).group(1)
    rows = re.findall(r'<li class="pick rv".*?</li>', picks, re.S)
    assert len(rows) == 3
    assert [re.search(r'class="pick-a" href="([^"]+)"', r).group(1) for r in rows] == [
        "scenarios.html",
        "try.html#have=docker%2Cagent&amp;want=agent-demo",
        "try.html#have=docker%2Cagent%2Ck8s&amp;want=own-cluster",
    ]
    for meta in ("no setup", "about 5 min", "about 20 min · read-only"):
        assert f'<span class="meta">{meta}</span>' in picks
    assert picks.count("data-copy-box") == 2 and picks.count('class="go"') == 3
    # What Karto does: one column of three numbered steps, no dot-dash markers.
    steps = re.search(r'<ol class="steps">(.*?)</ol>', landing, re.S).group(1)
    labels = re.findall(r'<p class="stp-lab">([^<]+)</p>', steps)
    assert labels == ["01 / reads every call", "02 / links what matches", "03 / keeps it usable"]
    assert steps.count('class="stp-code"') == 3 and steps.count('class="stp-res') == 3
    for text in ("passed", "refused", "image tag", "5 records · 4 links", "path_0005.rl · sha256 5c5a…"):
        assert text in steps
    # The slim footer sits after the dark closing section.
    assert landing.index('<section class="foot"') < landing.index('<footer class="sitefoot">')


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_landing_hero_skin_is_right_before_the_switch_script_runs(exported_sites, tmp_path):
    """The hero must not paint light on a dark load: a probe parsed right after
    the hero (before the footer's switch script) reads its computed colours."""
    import shutil

    syn_dir, _ = exported_sites["synthetic"]
    site = tmp_path / "site"
    shutil.copytree(syn_dir, site)
    index = site / "index.html"
    page = index.read_text(encoding="utf-8")
    probe = (
        "<script>(function(){var f=document.getElementById('kstack'),cs=getComputedStyle(f);"
        "window.__probe={theme:document.documentElement.dataset.theme,cls:f.className,"
        "acc:cs.getPropertyValue('--acc').trim(),paper:cs.getPropertyValue('--paper').trim(),"
        "hero:getComputedStyle(document.querySelector('.hanim')).backgroundColor,"
        "switchBound:!!document.querySelector('footer.sitefoot')}})();</script>"
    )
    marker = "</figure></section>"
    assert page.count(marker) == 1
    index.write_text(page.replace(marker, marker + probe), encoding="utf-8")
    driver = r"""
      (() => {
        const out = o => { const p = document.createElement('pre'); p.id = 'browser-result';
          p.textContent = JSON.stringify(o); document.body.appendChild(p); };
        const want = ['dark', 'neo', 'light'], i = +(sessionStorage.getItem('i') || -1);
        const seen = JSON.parse(sessionStorage.getItem('seen') || '[]');
        if (i >= 0) seen.push(window.__probe);
        if (i + 1 < want.length) {
          sessionStorage.setItem('seen', JSON.stringify(seen));
          sessionStorage.setItem('i', String(i + 1));
          localStorage.setItem('karto-color-scheme', want[i + 1]);
          location.reload();
          return;
        }
        out({ seen });
      })();
    """
    with _review_site_server(site, driver=driver) as base:
        res = _run_chrome(f"{base}/index.html?t=9", driver, tmp_path, use_cdp=True)
    dark, neo, light = res["seen"]
    for probe_res in (dark, neo, light):
        # Parsed before the footer and its switch script: the class is still the default.
        assert probe_res["switchBound"] is False and "sk-light" in probe_res["cls"], probe_res
    assert dark["theme"] == "dark" and dark["acc"] == "#f08a59" and dark["paper"] == "#0c0d0f"
    assert dark["hero"] == "rgb(12, 13, 15)"
    assert neo["theme"] == "neo" and neo["acc"] == "#0a6190" and neo["hero"] == "rgb(245, 247, 250)"
    assert light["theme"] == "light" and light["acc"] == "#bf4520" and light["hero"] == "rgb(245, 245, 245)"
