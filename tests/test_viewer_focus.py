"""Answer focus in the viewer: the page's own pure focus block, run in Node
with a stub sessionStorage (no browser dependency; skipped without Node)."""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from karto.demo import Demo
from karto.snapshot import session_snapshot

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "src/karto/viewer_page.html"

_HARNESS = r"""
const src = require("fs").readFileSync(0, "utf8");
const store = {};
let blocked = false;
global.sessionStorage = {
  getItem(k) { if (blocked) throw new Error("blocked"); return k in store ? store[k] : null; },
  setItem(k, v) { if (blocked) throw new Error("blocked"); store[k] = String(v); },
};
const api = new Function(src + "\nreturn {answerFocus, loadFocus, saveFocus};")();
const snaps = JSON.parse(process.env.SNAPS);
const view = (f) => ({ active: f.active, nodes: [...f.nodes].sort(), edges: [...f.edges].sort() });
const out = {
  found: view(api.answerFocus(snaps.found, false)),
  foundCalls: view(api.answerFocus(snaps.found, true)),
  building: view(api.answerFocus(snaps.building, true)),
  noPath: view(api.answerFocus(snaps.noPath, true)),
  defaultFocus: api.loadFocus(),
};
api.saveFocus(false);
out.afterOff = api.loadFocus();
api.saveFocus(true);
out.afterOn = api.loadFocus();
blocked = true;
out.blockedLoad = api.loadFocus();
api.saveFocus(false);  // must not throw
console.log(JSON.stringify(out));
"""


@pytest.fixture(scope="module")
def snaps(tmp_path_factory):
    """Real snapshots from the scripted demo: one with the found answer, one
    with no answer yet, one whose last answer found no path."""
    demo = Demo(ROOT / "proxy.yaml", tmp_path_factory.mktemp("ev"))
    asyncio.run(demo.scenario())
    try:
        assert not demo.failures
        restarting = session_snapshot(demo.runtime)
        answers = [json.loads(line) for line in (demo.runtime.ledger.directory / 'answers.jsonl').read_text().splitlines()]
        found = {**restarting, 'last_answer': next(a for a in answers if a['question'] == 'Why is checkout failing?')}
        release = {**found, 'last_answer': next(a for a in answers if a['found'])}
    finally:
        demo.runtime.close()
    assert found["last_answer"]["found"]
    building = {**found, "last_answer": None}
    no_path = {**found, "last_answer": {**found["last_answer"], "found": False}}
    return {"found": found, "building": building, "noPath": no_path, "release": release, "restarting": restarting}


def _run(snaps: dict) -> dict:
    page = PAGE.read_text(encoding="utf-8")
    block = page[page.index("  function nodeId(node)") : page.index("  function typeColor(label)")]
    result = subprocess.run(
        ["node", "-e", _HARNESS],
        input=block, capture_output=True, text=True, timeout=30,
        env={**os.environ, "SNAPS": json.dumps(snaps)},
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_focus_marks_exactly_the_answer_path(snaps):
    out = _run(snaps)
    answer = snaps["found"]["last_answer"]
    path_nodes = sorted(f"{n['type']}:{n['key']}" for n in answer["nodes"])
    path_edges = sorted(
        f"{h['edge_type']}|{h['from']['type']}:{h['from']['key']}|{h['to']['type']}:{h['to']['key']}"
        for h in answer["hops"]
    )
    assert out["found"] == {"active": True, "nodes": path_nodes, "edges": path_edges}
    # Every path edge is a real graph edge, so the page can find it.
    graph_edges = {
        f"{e['type']}|{e['from']['type']}:{e['from']['key']}|{e['to']['type']}:{e['to']['key']}"
        for e in snaps["found"]["edges"]
    }
    assert set(path_edges) <= graph_edges
    assert len(path_nodes) < snaps["found"]["node_count"]

    # With ToolCalls shown, the calls that observed a path node join the answer,
    # through their links; nothing else does.
    calls = out["foundCalls"]
    extra_nodes = set(calls["nodes"]) - set(path_nodes)
    extra_edges = set(calls["edges"]) - set(path_edges)
    assert extra_nodes and all(n.startswith("ToolCall:") for n in extra_nodes)
    assert extra_edges
    for edge in extra_edges:
        _, src, dst = edge.split("|")
        call, other = (src, dst) if src.startswith("ToolCall:") else (dst, src)
        assert call in extra_nodes and other in path_nodes


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_no_found_path_shows_everything_and_the_toggle_persists(snaps):
    out = _run(snaps)
    for case in ("building", "noPath"):
        assert out[case] == {"active": False, "nodes": [], "edges": []}, case
    assert out["defaultFocus"] is True
    assert out["afterOff"] is False and out["afterOn"] is True
    assert out["blockedLoad"] is True  # storage blocked: default focus on


CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")


def _browser_result(snap, driver, tmp_path, width=1105):
    page = PAGE.read_text().replace('</body>', '<script>' + driver + '</script></body>')

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = (json.dumps(snap).encode() if self.path == '/api/graph'
                    else b'{}' if self.path.startswith('/api/') else page.encode())
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Chrome's graceful teardown can stall on display/powerd/GPU shutdown, and
    # then its own shutdown watchdog kills it ("Teardown watchdog expired",
    # exit 2) after --dump-dom already wrote the page. The rendered DOM is the
    # subject under test, so take the dump and kill Chrome instead of trusting
    # its exit path.
    chunks: list[bytes] = []
    err: list[bytes] = []
    dumped = threading.Event()

    def drain_out():
        while chunk := proc.stdout.read1(1 << 16):
            chunks.append(chunk)
            if re.search(rb'<pre id="browser-result">.*?</pre>', b''.join(chunks)):
                break
        dumped.set()

    def drain_err():
        err.append(proc.stderr.read())

    readers = [threading.Thread(target=f, daemon=True) for f in (drain_out, drain_err)]
    try:
        proc = subprocess.Popen(
            [str(CHROME), '--headless=new', '--no-sandbox', '--disable-gpu',
             f'--user-data-dir={tempfile.mkdtemp(dir=tmp_path)}', f'--window-size={width},900',
             '--force-dark-mode', '--virtual-time-budget=4000', '--dump-dom',
             f'http://127.0.0.1:{server.server_port}/'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        for t in readers:
            t.start()
        complete = dumped.wait(40)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # Chrome exited on its own; macOS raises EPERM on its zombie
        proc.wait()
        for t in readers:
            t.join(timeout=5)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    stdout = b''.join(chunks).decode('utf-8', 'replace')
    stderr = b''.join(err).decode('utf-8', 'replace')
    diag = f'Chrome exit code {proc.returncode}: {stderr}\n--- stdout ---\n{stdout}'
    assert complete, f'Chrome produced no result dump within 40s.\n{diag}'
    match = re.search(r'<pre id="browser-result">(.*?)</pre>', stdout)
    assert match, f'Chrome produced no complete result dump.\n{diag}'
    return json.loads(html.unescape(match.group(1)))


def test_chrome_that_exits_after_the_dump_still_returns(tmp_path, monkeypatch):
    """Chrome may exit on its own right after --dump-dom; the helper's kill then
    lands on an unreaped zombie leader (EPERM on macOS) and must not error."""
    fake = tmp_path / 'fake-chrome'
    fake.write_text('#!/bin/sh\n'
                    'echo \'<html><body><pre id="browser-result">{"ok": true}</pre></body></html>\'\n')
    fake.chmod(0o755)
    monkeypatch.setattr(sys.modules[__name__], 'CHROME', fake)
    assert _browser_result({}, '', tmp_path) == {'ok': True}


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize('case', ['found', 'release'])
def test_answer_lane_in_browser(snaps, tmp_path, case):
    driver = r"""
    setTimeout(() => {
      const cards = () => [...document.querySelectorAll('#graph .node')];
      const text = (selector) => document.querySelector(selector)?.textContent || '';
      const rects = cards().map(n => n.querySelector('rect.body').getBoundingClientRect());
      const result = {
        keys: cards().map(n => n.getAttribute('data-key')),
        aligned: rects.every(r => r.y === rects[0].y),
        ordered: rects.every((r, i) => !i || r.x > rects[i-1].right),
        servers: cards().map(n => n.querySelector('.server')?.textContent || n.querySelector('.server-ic title')?.textContent),
        times: cards().map(n => n.querySelector('.source-time')?.textContent),
        offpath: text('#off-path'), timeline: text('#time-strip'),
        timelineKeys: [...document.querySelectorAll('#time-strip [data-key]')].map(n => n.dataset.key),
        labels: [...document.querySelectorAll('.elabel.onpath')].map(n => n.textContent),
        standaloneRules: [...document.querySelectorAll('.elabel.onpath tspan:nth-child(2)')].map(n => n.textContent),
        arrowsForward: [...document.querySelectorAll('.edge.onpath .wire')].map(n => n.getPointAtLength(0).x < n.getPointAtLength(n.getTotalLength()).x),
        joinsDashed: [...document.querySelectorAll('.edge.join.onpath .wire')].every(n => getComputedStyle(n).strokeDasharray !== 'none'),
        directSolid: [...document.querySelectorAll('.edge.onpath:not(.join) .wire')].every(n => getComputedStyle(n).strokeDasharray === 'none'),
        answer: text('#answer-body'), header: text('.counters'), joinTable: text('#joins'),
        tooltipKeys: cards().map(n => n.querySelector('title')?.textContent),
        minFont: Math.min(...[...document.querySelectorAll('#graph text')].map(n => parseFloat(getComputedStyle(n).fontSize))),
        // scrollWidth counts the wrapper's right padding, so compare the graph
        // itself against the visible width; the raw scrollWidth margin is only
        // a few px and flips with Chrome's scrollbar/padding accounting.
        scrolls: document.querySelector('#graph').getBoundingClientRect().width > document.querySelector('#graphwrap').clientWidth,
        scrollHint: text('#graph-subtitle').includes('scroll horizontally'),
      };
      cards()[0].focus();
      result.focusTooltip = text('#tip');
      result.focusStroke = getComputedStyle(cards()[0].querySelector('rect.body')).strokeWidth;
      cards()[0].dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true}));
      cards()[0].dispatchEvent(new KeyboardEvent('keydown', {key:'Escape', bubbles:true}));
      result.escapeHidesTip = document.querySelector('#tip').style.display === 'none';
      document.querySelector('#toggle-focus').click();
      result.fullCount = cards().length;
      result.fullColumns = [...document.querySelectorAll('.colhead')].map(n => n.textContent);
      document.querySelector('#toggle-calls').click();
      result.withCalls = cards().length;
      document.querySelector('#toggle-focus').click();
      result.laneWithCalls = cards().length;
      result.laneNote = text('#focus-note');
      document.querySelector('[data-theme-set="light"]').click();
      result.theme = document.documentElement.dataset.theme;
      const out = document.createElement('pre'); out.id = 'browser-result';
      out.textContent = JSON.stringify(result); document.body.appendChild(out);
    }, 1800);
    """
    result = _browser_result(snaps[case], driver, tmp_path)
    answer = snaps[case]['last_answer']
    assert result['keys'] == [n['key'] for n in answer['nodes']]
    assert result['aligned'] and result['ordered']
    expected_servers = {'Alert': 'Grafana', 'Pod': 'Kubernetes', 'ImageTag': 'Kubernetes', 'Commit': 'GitHub', 'PullRequest': 'GitHub'}
    expected_times = {'Alert': 'active since 10:05', 'Pod': 'started 10:03', 'ImageTag': 'time unknown', 'Commit': 'committed 10:01', 'PullRequest': 'merged 10:01'}
    assert result['servers'] == [expected_servers[n['type']] for n in answer['nodes']]
    assert result['times'] == [expected_times[n['type']] for n in answer['nodes']]
    assert result['arrowsForward'] == [case == 'found'] * len(answer['hops'])
    assert '+5 Pod' in result['offpath'] and 'not on the path' in result['offpath']
    assert 'Source time' in result['timeline'] and 'time unknown' in result['timeline']
    assert result['timelineKeys'][:-1] == [n['key'] for n in answer['time_order']['nodes']]
    assert any('BUILT_FROM' in label for label in result['labels'])
    assert result['standaloneRules'] == []
    assert result['joinsDashed'] and result['directSolid']
    assert answer['nodes'][0]['key'] in result['focusTooltip']
    assert float(result['focusStroke'].removesuffix('px')) >= 3
    assert result['escapeHidesTip']
    assert '1c1c15b53360a54ddf089e56e7153f1ad769fa10' not in result['answer']
    assert 'not fetched' in result['header'] and 'dangling' not in result['joinTable']
    assert all(n['key'] in title for n, title in zip(answer['nodes'], result['tooltipKeys']))
    assert result['minFont'] >= 12
    assert result['scrolls'] == (case == 'found')
    assert result['scrollHint'] == (case == 'found')
    assert result['fullCount'] == snaps['found']['node_count'] - sum(n['labels'][0] == 'ToolCall' for n in snaps['found']['nodes'])
    assert result['withCalls'] == snaps['found']['node_count']
    assert result['laneWithCalls'] == len(answer['nodes'])
    assert result['laneNote'].startswith(f"showing {len(answer['nodes'])} of ")
    assert result['theme'] == 'light'


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize("legacy", [False, True])
def test_call_receipts_show_credentials_or_not_recorded(snaps, tmp_path, legacy):
    snap = json.loads(json.dumps(snaps["found"]))
    for node in snap["nodes"]:
        if node["labels"] == ["ToolCall"]:
            for key in ("upstream", "credential_kinds", "credential_fingerprints"):
                node["props"].pop(key, None)
            if not legacy:
                node["props"].update(upstream="gateway", credential_kinds=["bearer"], credential_fingerprints=["a1b2c3d4e5f6"])
    result = _browser_result(snap, r"""
      setTimeout(() => {
        document.querySelector('#graph .node').focus();
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({tip: document.querySelector('#tip').textContent});
        document.body.appendChild(out);
      }, 1800);
    """, tmp_path)
    assert "credentials" in result["tip"]
    if legacy:
        assert "not recorded" in result["tip"]
    else:
        assert "bearer: a1b2c3d4e5f6" in result["tip"] and "gateway" in result["tip"]


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_restart_evidence_cards_and_tooltips_in_browser(snaps, tmp_path):
    result = _browser_result(snaps['restarting'], r"""
      setTimeout(() => {
        const cards = [...document.querySelectorAll('#graph .node')];
        const event = cards.find(n => n.getAttribute('data-key') === 'shop/payments-9a1b/BackOff');
        const pod = cards.find(n => n.getAttribute('data-key') === 'shop/payments-9a1b');
        event.focus();
        const eventTip = document.querySelector('#tip').textContent;
        pod.focus();
        const result = {eventTip, podTip: document.querySelector('#tip').textContent,
          eventTime: event.querySelector('.source-time').textContent,
          eventColor: getComputedStyle(event.querySelector('.body')).stroke,
          podColor: getComputedStyle(pod.querySelector('.body')).stroke};
        document.querySelector('#toggle-focus').click();
        result.columns = [...document.querySelectorAll('.colhead')].map(n => n.textContent);
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify(result); document.body.appendChild(out);
      }, 1800);
    """, tmp_path, width=1440)
    assert result['eventTime'] == 'event time 10:07'
    assert result['eventColor'] != result['podColor'] and result['eventColor'] != 'rgb(151, 162, 179)'
    assert 'Event' in result['columns']
    assert 'BackOff' in result['eventTip'] and 'Warning' in result['eventTip']
    for evidence in ['restart_count', '7', 'CrashLoopBackOff', 'OOMKilled', '137', '2026-11-15T10:06:00Z', '512Mi']:
        assert evidence in result['podTip']


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize('case', ['multiple', 'missing'])
def test_provenance_badges_fit_in_browser(snaps, tmp_path, case):
    snap = json.loads(json.dumps(snaps['found']))
    target_type = 'ImageTag' if case == 'multiple' else 'PullRequest'
    target = next(n for n in snap['last_answer']['nodes'] if n['type'] == target_type)
    if case == 'multiple':
        call = next(n for n in snap['nodes'] if n['labels'][0] == 'ToolCall' and n['props']['src_server'] == 'github')
        snap['edges'].append({'type': 'OBSERVED', 'from': {'type': 'ToolCall', 'key': call['props']['key']}, 'to': target, 'props': {}})
        snap['edge_count'] += 1
    else:
        snap['edges'] = [e for e in snap['edges'] if not (e['type'] == 'OBSERVED' and e['to'] == target)]
        for edge in snap['edges']:
            if edge['from'] == target or edge['to'] == target:
                edge['props']['call_ids'] = []
        snap['edge_count'] = len(snap['edges'])
    result = _browser_result(snap, r"""
      setTimeout(() => {
        const inspect = () => [...document.querySelectorAll('#graph .node')].map(n => {
          const body = n.querySelector('.body').getBoundingClientRect();
          const badge = (n.querySelector('.server-bg') || n.querySelector('.server-ic')).getBoundingClientRect();
          const server = (n.querySelector('.server') || n.querySelector('.server-ic')).getBoundingClientRect();
          const content = [...n.querySelectorAll('.type, .key')].map(t => t.getBoundingClientRect());
          const overlaps = (a,b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
          return {
            type: n.querySelector('.type').textContent,
            server: n.querySelector('.server')?.textContent || n.querySelector('.server-ic title')?.textContent,
            clear: content.every(r => !overlaps(r, badge) && r.left >= body.left && r.right <= body.right),
            badgeInside: badge.left >= body.left && badge.right <= body.right && badge.top >= body.top && badge.bottom <= body.bottom,
            serverInside: server.left >= badge.left && server.right <= badge.right,
          };
        });
        const result = {lane: inspect()};
        document.querySelector('#toggle-focus').click();
        document.querySelector('#toggle-calls').click();
        result.full = inspect();
        const out = document.createElement('pre'); out.id = 'browser-result'; out.textContent = JSON.stringify(result); document.body.appendChild(out);
      }, 1800);
    """, tmp_path, width=1440)
    expected = 'Kubernetes, GitHub' if case == 'multiple' else 'source unknown'
    for mode in ('lane', 'full'):
        card = next(n for n in result[mode] if n['type'] == target_type)
        assert card['server'] == expected
        assert all(n['clear'] and n['badgeInside'] and n['serverInside'] for n in result[mode])


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize('commit_time,pr_time,expected_utc', [
    ('2026-11-15T12:01:00+02:00', '2026-11-15T10:01:00Z', '2026-11-15T10:01:00.000Z'),
    ('2026-11-15T23:01:00-11:00', '2026-11-16T10:01:00+00:00', '2026-11-16T10:01:00.000Z'),
])
def test_source_times_display_and_group_in_utc(snaps, tmp_path, commit_time, pr_time, expected_utc):
    expected_tick = expected_utc[11:16]
    snap = json.loads(json.dumps(snaps['found']))
    for node in snap['nodes']:
        if node['labels'][0] == 'Commit' and node['props']['key'] == snap['last_answer']['nodes'][3]['key']:
            node['props']['time'] = commit_time
        elif node['labels'][0] == 'PullRequest':
            node['props']['time'] = pr_time
    result = _browser_result(snap, r"""
      setTimeout(() => {
        const cards = [...document.querySelectorAll('#graph .node')];
        const commit = cards.find(n => n.querySelector('.type').textContent === 'Commit');
        const pr = cards.find(n => n.querySelector('.type').textContent === 'PullRequest');
        commit.focus();
        const result = {
          commit: commit.querySelector('.source-time').textContent,
          pr: pr.querySelector('.source-time').textContent,
          tooltip: document.querySelector('#tip').textContent,
          groups: [...document.querySelectorAll('.time-group')].map(g => ({
            tick: g.querySelector('time').textContent, instant: g.querySelector('time').dateTime,
            types: [...g.querySelectorAll('.time-record b')].map(n => n.textContent.trim()),
            titles: [...g.querySelectorAll('.time-record')].map(n => n.title),
          })),
        };
        const out = document.createElement('pre'); out.id = 'browser-result'; out.textContent = JSON.stringify(result); document.body.appendChild(out);
      }, 1800);
    """, tmp_path, width=1440)
    assert result['commit'] == 'committed ' + expected_tick
    assert result['pr'] == 'merged ' + expected_tick
    assert commit_time in result['tooltip']
    assert len(result['groups']) == 3
    group = next(g for g in result['groups'] if 'Commit' in g['types'])
    assert group['types'] == ['Commit', 'PullRequest'] and group['tick'] == expected_tick
    assert group['instant'] == expected_utc
    assert any(commit_time in title for title in group['titles'])
    assert any(pr_time in title for title in group['titles'])
    assert [g['instant'] for g in result['groups']] == sorted(g['instant'] for g in result['groups'])
    assert all(g['instant'].endswith('Z') for g in result['groups'])


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_unusable_source_times_stay_unknown_in_browser(snaps, tmp_path):
    snap = json.loads(json.dumps(snaps['found']))
    for node in snap['nodes']:
        if node['labels'][0] == 'Commit':
            node['props']['time'] = '2026-11-15T10:01:00'
        elif node['labels'][0] == 'PullRequest':
            node['props']['time'] = 'not-a-time'
    result = _browser_result(snap, r"""
      setTimeout(() => {
        const result = {
          cards: [...document.querySelectorAll('#graph .node')].filter(n => ['Commit', 'PullRequest'].includes(n.querySelector('.type').textContent)).map(n => n.querySelector('.source-time').textContent),
          unknown: [...document.querySelectorAll('.unknown-time .time-record b')].map(n => n.textContent.trim()),
          known: [...document.querySelectorAll('.time-group time')].map(n => n.textContent),
        };
        const out = document.createElement('pre'); out.id = 'browser-result'; out.textContent = JSON.stringify(result); document.body.appendChild(out);
      }, 1800);
    """, tmp_path)
    assert result['cards'] == ['time unknown', 'time unknown']
    assert result['unknown'] == ['ImageTag', 'Commit', 'PullRequest']
    assert result['known'] == ['10:03', '10:05']


@pytest.fixture(scope="module")
def gitops_snap(tmp_path_factory):
    from karto.config import build_runtime
    from karto.graph_tools import GraphPathTool
    from test_gitops_mapping import APP, FREIGHT, POD_KEY, _map_all

    runtime = build_runtime(ROOT / 'proxy.yaml', evidence_root=tmp_path_factory.mktemp('gitops'))
    try:
        _map_all(runtime.mapper)
        GraphPathTool(runtime.graph, runtime.mapper, runtime.ledger)(
            start='Freight:' + FREIGHT, end='Application:' + APP,
            question='Which application is linked to the current freight?',
        )
        freight = session_snapshot(runtime)
        GraphPathTool(runtime.graph, runtime.mapper, runtime.ledger)(start='Pod:' + POD_KEY, end_type='ImageTag')
        return {'freight': freight, 'pod': session_snapshot(runtime)}
    finally:
        runtime.close()


@pytest.fixture(scope="module")
def config_snap(tmp_path_factory):
    """The config-lineage cards: Commit/PullRequest nodes carrying their
    repository (the review's repo-badge repro)."""
    from karto.config import build_runtime
    from test_config_lineage import _map_config_lineage

    runtime = build_runtime(ROOT / 'proxy.yaml', evidence_root=tmp_path_factory.mktemp('config'))
    try:
        _map_config_lineage(runtime.mapper)
        return session_snapshot(runtime)
    finally:
        runtime.close()


_REPO_BADGE_DRIVER = r"""
      setTimeout(() => {
        const theme = THEME;
        document.documentElement.setAttribute('data-theme', theme);
        const result = {
          theme: theme,
          bg: getComputedStyle(document.body).backgroundColor,
          badges: 0, overlap: [], outside: [], contrast: true,
        };
        for (const card of document.querySelectorAll('#graph .node')) {
          const badge = card.querySelector('.repo-bg');
          if (!badge) continue;
          result.badges += 1;
          const b = badge.getBoundingClientRect();
          const body = card.querySelector('.body').getBoundingClientRect();
          if (b.left < body.left - 0.5 || b.right > body.right + 0.5 || b.top < body.top - 0.5 || b.bottom > body.bottom + 0.5) {
            result.outside.push(card.getAttribute('data-key'));
          }
          const chip = getComputedStyle(badge).fill;
          const repoText = card.querySelector('text.repo');
          if (repoText && getComputedStyle(repoText).fill === chip) result.contrast = false;
          const keyBg = getComputedStyle(card.querySelector('.body')).fill;
          for (const key of card.querySelectorAll('.key')) {
            const k = key.getBoundingClientRect();
            if (k.left < b.right && k.right > b.left && k.top < b.bottom && k.bottom > b.top) {
              result.overlap.push(card.getAttribute('data-key') + ' key ' + key.textContent);
            }
            if (getComputedStyle(key).fill === keyBg) result.contrast = false;
          }
        }
        const out = document.createElement('pre'); out.id = 'browser-result'; out.textContent = JSON.stringify(result); document.body.appendChild(out);
      }, 1800);
"""


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize('width', [1440, 1105])
@pytest.mark.parametrize('theme,background', [
    ('light', 'rgb(247, 247, 245)'),
    ('dark', 'rgb(14, 14, 12)'),
])
def test_repo_badge_never_covers_the_key(config_snap, tmp_path, width, theme, background):
    # Review blocker 3: the repo badge must not cover the key text, at both
    # window widths and in both themes, in a real browser.
    result = _browser_result(
        config_snap,
        _REPO_BADGE_DRIVER.replace('THEME', json.dumps(theme)),
        tmp_path,
        width=width,
    )
    assert result['bg'] == background  # the requested theme really rendered
    assert result['badges'] == 4  # two Commit and two PullRequest cards
    assert result['overlap'] == []
    assert result['outside'] == []
    assert result['contrast']


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize('case', ['freight', 'pod'])
def test_gitops_cards_preserve_keys_and_do_not_overlap_badges(gitops_snap, tmp_path, case):
    result = _browser_result(gitops_snap[case], r"""
      setTimeout(() => {
        const cards = [...document.querySelectorAll('#graph .node')];
        const result = {
          keys: cards.map(n => [...n.querySelectorAll('.key')].map(t => t.textContent).join('')),
          labels: cards.map(n => n.querySelector('.type').textContent),
          headerFits: cards.every(n => n.querySelector('.type').getBoundingClientRect().right + 4 <= n.querySelector('.server-bg, .server-ic').getBoundingClientRect().left),
          allUnknown: cards.every(n => n.querySelector('.source-time').textContent === 'time unknown'),
          unknown: document.querySelector('.unknown-time')?.textContent,
          known: document.querySelector('.time-known') !== null,
        };
        document.querySelector('#toggle-focus').click();
        result.columns = [...document.querySelectorAll('.colhead')].map(n => n.textContent);
        const overlaps = (a,b) => a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
        const obstacles = [...document.querySelectorAll('.colhead, .colcount, .node rect.body')].map(n => n.getBoundingClientRect());
        result.labelsClear = [...document.querySelectorAll('.elabel.onpath')].every(n => obstacles.every(r => !overlaps(n.getBoundingClientRect(), r)));
        const out = document.createElement('pre'); out.id = 'browser-result'; out.textContent = JSON.stringify(result); document.body.appendChild(out);
      }, 1800);
    """, tmp_path, width=1440)
    if case == 'freight':
        assert result['labels'] == ['Freight', 'Stage', 'Application']
        assert result['keys'] == ['mcgp/704a163', 'mcgp/checkout', 'argocd/mcgp-demo']
        assert result['allUnknown'] and not result['known']
        assert 'Freight' in result['unknown'] and 'Stage' in result['unknown'] and 'Application' in result['unknown']
    else:
        assert result['labels'] == ['Pod', 'ImageTag']
        assert result['keys'] == ['mcgp-demo/checkout-6d7f8', 'registry.alter.lab/mcgp-demo/checkout:7caff36']
        assert not result['allUnknown'] and result['known']
    assert result['headerFits'] and result['labelsClear']
    assert result['columns'] == ['Pod', 'Application', 'Stage', 'Freight', 'ImageTag']


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_metric_card_shows_value_and_time_in_browser(snaps, tmp_path):
    snap = json.loads(json.dumps(snaps['found']))
    snap['last_answer'] = None
    snap['nodes'].append({
        'labels': ['Metric'],
        'props': {'key': 'shop/payments-9a1b/container_memory_working_set_bytes/2026-11-15T10:06:00Z',
                  'value': '529530880', 'unit': 'bytes', 'metric': 'container_memory_working_set_bytes',
                  'namespace': 'shop', 'pod': 'payments-9a1b',
                  'time': '2026-11-15T10:06:00Z', 'time_meaning': 'observed_at'},
    })
    snap['nodes'].append({
        'labels': ['Metric'],
        'props': {'key': 'shop/payments-9a1b/memory/2026-11-15T10:06:00Z',
                  'value': '505Mi', 'unit': 'bytes', 'metric': 'memory',
                  'namespace': 'shop', 'pod': 'payments-9a1b',
                  'observed_at': '2026-11-15T10:06:12Z'},
    })
    result = _browser_result(snap, r"""
      setTimeout(() => {
        const cards = [...document.querySelectorAll('#graph .node')];
        const metric = cards.find(n => n.getAttribute('data-key').startsWith('shop/payments-9a1b/container_memory'));
        const sampled = cards.find(n => n.getAttribute('data-key').startsWith('shop/payments-9a1b/memory/'));
        const pod = cards.find(n => n.getAttribute('data-key') === 'shop/payments-9a1b');
        const rect = (n) => n.getBoundingClientRect();
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({
          type: metric.querySelector('.type').textContent,
          value: metric.querySelector('.value')?.textContent,
          time: metric.querySelector('.source-time')?.textContent,
          sampledTime: sampled.querySelector('.source-time')?.textContent,
          podHasValue: pod.querySelector('.value') !== null,
          valueAboveTime: rect(metric.querySelector('.value')).bottom <= rect(metric.querySelector('.source-time')).top,
        });
        document.body.appendChild(out);
      }, 1800);
    """, tmp_path)
    assert result['type'] == 'Metric observation'
    assert result['value'] == '529530880 bytes'
    assert result['time'] == 'observed at 10:06'
    # A pods_top sample has no source time: the card says so and the call time
    # is never presented as a source time.
    assert result['sampledTime'] == 'sampled at call time'
    assert not result['podHasValue']
    assert result['valueAboveTime']


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_no_path_notes_and_untrusted_strings_in_browser(snaps, tmp_path):
    payload = '<img src=x onerror="window.injected=1">'
    snap = json.loads(json.dumps(snaps['noPath']))
    snap['last_answer']['question'] = payload
    snap['last_answer']['hints'] = [{'hint': payload, 'rule': payload, 'produced_by': payload}]
    snap['nodes'][1]['props']['key'] = payload
    result = _browser_result(snap, r"""
      setTimeout(() => {
        const result = {
          laneHidden: document.querySelector('#off-path').hidden && document.querySelector('#time-strip').hidden,
          count: document.querySelectorAll('#graph .node').length,
          note: document.querySelector('[role=note]')?.textContent,
          question: document.querySelector('.q')?.textContent,
          key: [...document.querySelectorAll('#graph .key')].map(n => n.textContent).join(''),
          injected: Boolean(window.injected || document.querySelector('img')),
        };
        const out = document.createElement('pre'); out.id = 'browser-result'; out.textContent = JSON.stringify(result); document.body.appendChild(out);
      }, 1800);
    """, tmp_path)
    assert result['laneHidden'] and result['count'] == 20
    assert payload in result['note'] and payload == result['question']
    assert payload in result['key'] and not result['injected']


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
@pytest.mark.parametrize('case', ['found', 'partial', 'noPath'])
def test_slim_agent_answer_panel_in_browser(snaps, tmp_path, case):
    snap = json.loads(json.dumps(snaps['found']))
    if case == 'partial':
        snap['last_answer'] = {**snap['last_answer'], 'found': False, 'partial': True,
                               'missing': {'record': 'Commit', 'hint': 'chain stops at the missing Commit'}}
    elif case == 'noPath':
        snap['last_answer'] = {**snap['last_answer'], 'found': False, 'partial': False,
                               'hints': [{'hint': 'no Commit linked to the PR', 'rule': 'r', 'produced_by': 'github'}]}
    result = _browser_result(snap, r"""
      setTimeout(() => {
        const body = document.getElementById('answer-body');
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({
          heading: document.querySelector('aside h2').textContent,
          inspectorGone: !document.getElementById('rp-inspector'),
          question: body.querySelector('.q')?.textContent || '',
          chips: body.querySelectorAll('.path-chips').length,
          evidence: body.textContent.includes('evidence:'),
          caveat: (body.textContent.match(/linked, not a cause/g) || []).length,
          missingHint: body.textContent.includes('chain stops at the missing Commit'),
          hints: body.querySelectorAll('.hint').length,
          badge: document.getElementById('answer-badges').textContent,
          proseHidden: document.getElementById('rp-prose').hidden,
        });
        document.body.appendChild(out);
      }, 1800);
    """, tmp_path)
    assert result['heading'] == 'Agent answer'
    assert result['inspectorGone']
    assert result['chips'] == 0 and not result['evidence']
    assert result['proseHidden']  # the prose answer belongs to the replay
    assert result['question']  # the live viewer shows the question nowhere else
    if case == 'noPath':
        assert result['hints'] == 1 and 'no path' in result['badge']
    else:
        assert result['caveat'] == 0
    if case == 'partial':
        assert result['missingHint'] and 'partial' in result['badge']


def test_toggle_is_a_pressed_button_and_respects_reduced_motion():
    page = PAGE.read_text(encoding="utf-8")
    assert '<button id="toggle-focus" class="session-only" aria-pressed="true"' in page
    # The toggles sit in the graph heading, after the View select and before
    # (not inside) the Relate actions, so they survive the Relate icons hiding.
    heading = page[page.index('<div class="graph-heading">') : page.index('<div id="relate-popover"')]
    assert heading.index('id="view-controls"') < heading.index('id="toggle-focus"')
    assert heading.index('id="toggle-focus"') < heading.index('id="toggle-calls"')
    assert heading.index('id="toggle-calls"') < heading.index('id="relate-actions"')
    controls = page[page.index('<div class="controls">') : page.index("</header>")]
    assert 'id="toggle-focus"' not in controls and 'id="toggle-calls"' not in controls
    css = page[page.index("<style>") : page.index("</style>")]
    reduced = css[css.index("prefers-reduced-motion: reduce") :]
    assert "transition: none" in reduced[: reduced.index("}\n  }")]


@pytest.mark.skipif(not CHROME.exists(), reason="headless Chrome is not installed")
def test_edge_tooltip_shows_linked_by_rule_and_match_in_browser(snaps, tmp_path):
    result = _browser_result(snaps['found'], r"""
      setTimeout(() => {
        const edges = [...document.querySelectorAll('#graph .edge')];
        const runs = edges.find(e => (e.getAttribute('aria-label') || '').startsWith('RUNS_IMAGE '));
        const built = edges.find(e => (e.getAttribute('aria-label') || '').startsWith('BUILT_FROM '));
        runs.focus();
        const runsTip = document.querySelector('#tip').textContent;
        built.focus();
        const builtTip = document.querySelector('#tip').textContent;
        const out = document.createElement('pre'); out.id = 'browser-result';
        out.textContent = JSON.stringify({runsTip, builtTip});
        document.body.appendChild(out);
      }, 1800);
    """, tmp_path, width=1440)
    assert 'Linked by' in result['runsTip']
    assert 'kubernetes/pods_list:Pod-[RUNS_IMAGE]->(ImageTag) (same-record)' in result['runsTip']
    assert 'Linked by' in result['builtTip']
    assert 'ImageTag.tag -> Commit.sha (normalised:strip_v_prefix+lowercase)' in result['builtTip']
