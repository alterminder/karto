from __future__ import annotations

import json
from pathlib import Path
import html
import re
import subprocess

import pytest

from karto.config import build_runtime
from karto.graph_tools import GraphPathTool
from test_viewer import _request, _seed_graph, _serving

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def history(tmp_path):
    runs = []
    for question in ('First incident', 'Second incident'):
        runtime = build_runtime(ROOT / 'proxy.yaml', evidence_root=tmp_path)
        _seed_graph(runtime)
        tool = GraphPathTool(runtime.graph, runtime.mapper, runtime.ledger)
        tool(start='Pod:shop/one', end_type='ImageTag', question=question)
        tool(start='Pod:shop/missing', end_type='PullRequest', question='Where is the change?')
        runtime.close()
        runs.append(runtime)
    live = build_runtime(ROOT / 'proxy.yaml', evidence_root=tmp_path)
    live.graph.upsert_node('Pod', 'live/only', {'name': 'only'})
    try:
        yield tmp_path, runs, live
    finally:
        live.close()


def get(port, path):
    status, _, body = _request(port, 'GET', path)
    return status, json.loads(body)


def test_incidents_list_newest_first_with_counts_and_verified_path(history):
    root, runs, live = history
    with _serving(live) as (_, client):
        def checks(port):
            status, listing = get(port, '/api/incidents')
            assert status == 200
            assert [r['run_id'] for r in listing['incidents']] == [r.run_id for r in reversed(runs)]
            latest = listing['incidents'][0]
            assert latest['questions'] == ['Second incident', 'Where is the change?']
            assert latest['answer_count'] == 2 and latest['path_count'] == 1
            assert latest['hints_count'] >= 1 and latest['refused_call_count'] == 0
            assert latest['checked']['node_counts'] == {'Pod': 2, 'ImageTag': 2, 'ToolCall': 1}
            assert latest['started_at'] <= latest['ended_at']
            assert latest['timing'] is None
            status, detail = get(port, '/api/incidents/' + runs[1].run_id)
            assert status == 200
            answer = detail['answers'][0]
            assert answer['verification'] == 'verified'
            snap = answer['snapshot']
            assert snap['last_answer']['question'] == 'Second incident'
            assert {n['labels'][0] for n in snap['nodes']} == {'Pod', 'ImageTag', 'ToolCall'}
            assert len([n for n in snap['nodes'] if n['labels'][0] == 'Pod']) == 1
            assert any(e['type'] == 'OBSERVED' for e in snap['edges'])
            assert detail['answers'][1]['verification'] == 'no_path'
        client(checks)


@pytest.mark.parametrize('suffix', ['../session.json', '%2e%2e%2fsession.json', 'a' * 31, 'g' * 32, 'a' * 32 + '/../../', 'a' * 32 + '%2f..'])
def test_incident_ids_reject_traversal_and_non_uuid_hex(history, suffix):
    _, _, live = history
    with _serving(live) as (_, client):
        client(lambda port: assert_status(port, '/api/incidents/' + suffix, 400))


def assert_status(port, path, status):
    assert get(port, path)[0] == status


def test_incident_corruption_is_not_drawn_and_records_are_skipped_with_notes(history):
    root, runs, live = history
    directory = runs[1].ledger.directory
    (directory / 'path_0001.rl').write_bytes(b'tampered')
    with (directory / 'answers.jsonl').open('a') as f:
        f.write('not json\n')
    (directory / 'checked.json').write_text('{broken')
    (directory / 'session.json').write_text('[]')
    with _serving(live) as (_, client):
        def checks(port):
            status, detail = get(port, '/api/incidents/' + runs[1].run_id)
            assert status == 200 and len(detail['answers']) == 2
            assert detail['answers'][0]['verification'] == 'unverified'
            assert detail['answers'][0]['snapshot'] is None
            assert any('digest' in note for note in detail['notes'])
            assert any('answers.jsonl' in note for note in detail['notes'])
            assert any('checked.json' in note for note in detail['notes'])
            assert any('session.json' in note for note in detail['notes'])
            (directory / 'path_0001.rl').unlink()
            assert get(port, '/api/incidents/' + runs[1].run_id)[1]['answers'][0]['snapshot'] is None
        client(checks)


@pytest.mark.parametrize('kind', ['database', 'answer'])
def test_corrupt_but_digest_matching_evidence_is_not_drawn(history, kind):
    import hashlib

    root, runs, live = history
    directory = runs[1].ledger.directory
    records = [json.loads(line) for line in (directory / 'answers.jsonl').read_text().splitlines()]
    if kind == 'database':
        data = b'not a database'
        (directory / 'path_0001.rl').write_bytes(data)
        records[0]['path_subgraph_sha256'] = hashlib.sha256(data).hexdigest()
    else:
        records[0]['nodes'][0]['key'] = 'not-in-the-path-store'
    (directory / 'answers.jsonl').write_text('\n'.join(json.dumps(r) for r in records) + '\n')
    with _serving(live) as (_, client):
        def checks(port):
            status, detail = get(port, '/api/incidents/' + runs[1].run_id)
            assert status == 200
            assert detail['answers'][0]['verification'] == 'unverified'
            assert detail['answers'][0]['snapshot'] is None
            assert detail['notes']
        client(checks)


def test_incident_files_cannot_escape_the_run(history, tmp_path):
    root, runs, live = history
    directory = runs[1].ledger.directory
    answers = directory / 'answers.jsonl'
    records = [json.loads(line) for line in answers.read_text().splitlines()]
    records[0]['path_subgraph_file'] = '../' + runs[0].run_id + '/path_0001.rl'
    answers.write_text('\n'.join(json.dumps(r) for r in records) + '\n')
    (root / ('f' * 32)).symlink_to(runs[0].ledger.directory, target_is_directory=True)
    with _serving(live) as (_, client):
        def checks(port):
            assert_status(port, '/api/incidents/' + 'f' * 32, 404)
            assert_status(port, '/api/incidents/' + 'e' * 32, 404)
            detail = get(port, '/api/incidents/' + runs[1].run_id)[1]
            assert detail['answers'][0]['verification'] == 'unverified'
            assert detail['answers'][0]['snapshot'] is None
        client(checks)


@pytest.mark.parametrize('invalid', [float('nan'), -1, True, 10 ** 400, 'missing-response-bytes'])
def test_timing_reader_handles_overlap_top_tools_and_corrupt_records(history, invalid):
    from karto.incidents import list_incidents, read_incident
    from karto.ledger import SCHEMA_VERSION

    root, runs, _ = history
    directory = runs[1].ledger.directory
    calls = [{
        'schema_version': SCHEMA_VERSION, 'record': 'tool_call',
        'session_id': runs[1].run_id, 'call_id': str(i), 'server': 'github', 'tool': f'tool_{i}',
        'started_at': '2026-11-19T00:00:00Z', 'ended_at': '2026-11-19T00:00:00.1Z',
        'start_offset_ms': i * 10, 'duration_ms': 100, 'upstream_ms': 80, 'proxy_ms': 20,
        'response_bytes': 40 * i,
    } for i in range(6)]
    if invalid == 'missing-response-bytes':
        calls[0].pop('response_bytes')
    else:
        calls.append({**calls[0], 'call_id': 'corrupt', 'duration_ms': invalid})
    calls.append({**calls[0], 'call_id': 'unfinished', 'record': 'call_pending'})
    (directory / 'calls.jsonl').write_text('\n'.join(json.dumps(c) for c in calls) + '\n')
    listing = list_incidents(root)['incidents']
    assert {run['run_id'] for run in listing} == {run.run_id for run in runs}
    detail = read_incident(root, runs[1].run_id)
    timing = detail['timing']
    assert timing['wall_ms'] == 150 and timing['agent_ms'] == 0
    assert timing['upstream_ms'] == 480 and timing['proxy_ms'] == 120
    assert timing['overlap_ms'] == 450 and timing['partial']
    assert timing['response_bytes'] == 600 and timing['response_tokens_estimate'] == 150
    assert timing['unknown_response_sizes'] == (1 if invalid == 'missing-response-bytes' else 0)
    assert [t['tool'] for t in timing['top_tools']] == ['tool_5', 'tool_4', 'tool_3', 'tool_2', 'tool_1']
    assert any('partial' in n for n in detail['notes'])
    assert detail['answers'][0]['verification'] == 'verified'


CHROME = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')


@pytest.mark.skipif(not CHROME.exists(), reason='headless Chrome is not installed')
@pytest.mark.parametrize('state', ['verified', 'unverified', 'timed'])
def test_incident_tab_reads_fixture_evidence_in_browser(history, tmp_path, monkeypatch, state):
    from karto import viewer
    from karto.policy import Refusal

    root, runs, live = history
    directory = runs[1].ledger.directory
    payload = '<img src=x onerror="window.injected=1">'
    runs[1].ledger.record_refusal(Refusal('r1', payload, 'write', 'write', '2026-11-17T12:00:00Z'))
    if state == 'unverified':
        (directory / 'path_0001.rl').write_bytes(b'changed')
    if state == 'timed':
        (directory / 'calls.jsonl').write_text(json.dumps({
            'schema_version': 2, 'record': 'tool_call', 'session_id': runs[1].run_id,
            'call_id': 'measured', 'server': payload, 'tool': 'get_commit',
            'started_at': '2026-11-19T00:00:00Z', 'ended_at': '2026-11-19T00:00:00.038Z',
            'start_offset_ms': 0, 'duration_ms': 38, 'upstream_ms': 28, 'proxy_ms': 10,
            'response_bytes': 400,
        }) + '\n')
    driver = r'''
      const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
      (async () => {
        try {
          await wait(500);
          document.querySelector('#tab-incidents').click();
          await wait(500);
          document.querySelector('#incident-list button').click();
          await wait(700);
          document.querySelector('#incident-answers button').click();
          await wait(200);
          const cards = [...document.querySelectorAll('#incidents-view .node')];
          const rects = cards.map(n => n.querySelector('rect.body').getBoundingClientRect());
          const result = {
            runs: document.querySelectorAll('#incident-list button').length,
            active: document.querySelector('#tab-incidents').getAttribute('aria-current'),
            sessionHidden: document.querySelector('#session-view').hidden,
            keys: cards.map(n => n.dataset.key),
            lane: rects.every((r, i) => !i || (r.y === rects[0].y && r.x > rects[i-1].right)),
            detail: document.querySelector('#incident-detail').textContent,
            timing: document.querySelector('#incident-list button .run-timing').textContent,
            answer: document.querySelector('#incident-answer-body').textContent,
            injected: Boolean(window.injected || document.querySelector('img')),
            minFont: Math.min(...[...document.querySelectorAll('#incidents-view button, #incidents-view .meta, #incidents-view svg text')].map(n => parseFloat(getComputedStyle(n).fontSize))),
          };
          if (cards.length) { cards[0].focus(); result.tooltip = document.querySelector('#tip').textContent; }
          document.querySelectorAll('#incident-answers button')[1].click();
          result.noPathCount = document.querySelectorAll('#incidents-view .node').length;
          result.hints = document.querySelector('#incident-answer-body').textContent;
          document.querySelector('[data-theme-set="light"]').click();
          result.theme = document.documentElement.dataset.theme;
          document.querySelector('#tab-session').click();
          await wait(100);
          result.restored = !document.querySelector('#session-view').hidden && document.querySelector('#session-view #graphwrap') !== null && document.querySelectorAll('#session-view .node').length === 1 && document.querySelector('#session-view .node').dataset.key === 'live/only';
          document.querySelector('#tab-connections').click();
          await wait(100);
          result.connectionsVisible = !document.querySelector('#connections-view').hidden && document.querySelector('#incidents-view').hidden;
          const fetchNow = window.fetch.bind(window);
          window.fetch = async (...args) => {
            const response = await fetchNow(...args);
            if (String(args[0]).startsWith('/api/incidents/')) await wait(350);
            return response;
          };
          document.querySelector('#tab-incidents').click();
          await wait(500);
          document.querySelector('#incident-list button').click();
          document.querySelector('#tab-session').click();
          await wait(700);
          result.lateResponseRestored = !document.querySelector('#session-view').hidden && !document.querySelector('#graphwrap').hidden;
          const out = document.createElement('pre'); out.id = 'browser-result'; out.textContent = JSON.stringify(result); document.body.appendChild(out);
        } catch (e) {
          const out = document.createElement('pre'); out.id = 'browser-result'; out.textContent = JSON.stringify({error:String(e)}); document.body.appendChild(out);
        }
      })();
    '''
    page = viewer.PAGE_PATH.read_text().replace('</body>', '<script>' + driver + '</script></body>')
    page_path = tmp_path / 'browser.html'
    page_path.write_text(page)
    monkeypatch.setattr(viewer, 'PAGE_PATH', page_path)
    with _serving(live) as (_, client):
        def checks(port):
            proc = subprocess.run([
                str(CHROME), '--headless=new', '--no-sandbox', '--disable-gpu',
                f'--user-data-dir={tmp_path / "chrome"}', '--window-size=1440,1000',
                '--force-dark-mode', '--virtual-time-budget=7000', '--dump-dom',
                f'http://127.0.0.1:{port}/',
            ], capture_output=True, text=True, timeout=40)
            assert proc.returncode == 0, proc.stderr
            match = re.search(r'<pre id="browser-result">(.*?)</pre>', proc.stdout)
            assert match, proc.stdout
            result = json.loads(html.unescape(match.group(1)))
            assert 'error' not in result, result
            assert result['runs'] == 2 and result['active'] == 'page' and result['sessionHidden']
            if state == 'timed':
                assert result['timing'] == '38.0 ms start to finish · upstream 28.0 ms · proxy 10.0 ms · agent gaps 0.0 ms · 1 calls · 400 bytes · ~100 tokens (estimate, bytes/4)'
                assert 'Largest responses' in result['detail'] and '400 bytes' in result['detail']
            else:
                assert result['timing'] == 'Timing unavailable'
            assert result['keys'] == ([] if state == 'unverified' else ['shop/one', 'tag-one'])
            assert result['lane'] and result['minFont'] >= 12
            assert '2 Pod' in result['detail'] and 'Refused calls' in result['detail'] and payload in result['detail']
            assert not result['injected'] and result['noPathCount'] == 0
            assert 'Hints' in result['hints'] and 'Pod:shop/one' in result['hints']
            assert result['restored'] and result['connectionsVisible'] and result['theme'] == 'light'
            assert result['lateResponseRestored']
            if state != 'unverified':
                assert 'shop/one' in result['tooltip']
            else:
                assert 'unverified' in result['answer']
        client(checks)


def test_incident_reader_caps_records_and_file_sizes(history):
    from karto import incidents

    root, runs, live = history
    directory = runs[1].ledger.directory
    record = json.loads((directory / 'answers.jsonl').read_text().splitlines()[1])
    (directory / 'answers.jsonl').write_text((json.dumps(record) + '\n') * (incidents.MAX_RECORDS + 1))
    result = incidents.read_incident(root, runs[1].run_id)
    assert len(result['answers']) == incidents.MAX_RECORDS
    assert any('limit' in note for note in result['notes'])
    with (directory / 'answers.jsonl').open('wb') as f:
        f.truncate(incidents.MAX_JSON_BYTES + 1)
    result = incidents.read_incident(root, runs[1].run_id)
    assert result['answers'] == []
    assert any('limit' in note for note in result['notes'])
