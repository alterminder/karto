from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import relate

from .ledger import SCHEMA_VERSION, SUPPORTED_SCHEMA_VERSIONS
from .evidence import read_run_timing
from .routes import read_run_routes

RUN_ID = re.compile(r"[0-9a-f]{32}")
PATH_FILE = re.compile(r"path_[0-9]{4,8}\.rl")
ACTION_CHECK_FILE = re.compile(r"action_check_[0-9]{4,8}\.json")
MAX_RUNS = 100
MAX_SCAN = 10000
MAX_RECORDS = 200
MAX_JSON_BYTES = 1024 * 1024
MAX_PATH_BYTES = 8 * 1024 * 1024
MAX_PATH_TOTAL = 32 * 1024 * 1024
MAX_PATHS = 20
MAX_NODES = 1000
MAX_EDGES = 5000


def _read(directory: Path, name: str, limit: int) -> bytes:
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('not a regular file')
            if info.st_size > limit:
                raise ValueError('size limit')
            data = handle.read(limit + 1)
            if len(data) > limit:
                raise ValueError('size limit')
            return data
    finally:
        os.close(directory_fd)


def _records(
    directory: Path, name: str, notes: list[str], *, lines: bool = False,
    max_records: int | None = MAX_RECORDS,
) -> list[dict]:
    try:
        data = _read(directory, name, MAX_JSON_BYTES).decode('utf-8')
    except FileNotFoundError:
        notes.append(f'{name}: missing; skipped')
        return []
    except (OSError, ValueError):
        notes.append(f'{name}: unreadable or size limit; skipped')
        return []
    result = []
    chunks = data.splitlines() if lines else [data]
    for chunk in chunks[:max_records]:
        try:
            record = json.loads(chunk)
            # Version 1 records (short node keys) stay readable as written.
            if not isinstance(record, dict) or record.get('schema_version') not in SUPPORTED_SCHEMA_VERSIONS:
                raise ValueError('unsupported record')
            result.append(record)
        except (ValueError, RecursionError):
            notes.append(f'{name}: corrupt or unsupported record; skipped')
    if max_records is not None and len(chunks) > max_records:
        notes.append(f'{name}: record limit; remaining records skipped')
    return result


def _valid_answer(record: dict) -> bool:
    def ref(value: Any) -> bool:
        return isinstance(value, dict) and all(isinstance(value.get(k), str) for k in ('type', 'key'))

    return (
        record.get('record') == 'answer_path'
        and isinstance(record.get('found'), bool)
        and isinstance(record.get('partial', False), bool)
        and (record.get('missing') is None or isinstance(record.get('missing'), dict))
        and (record.get('question') is None or isinstance(record.get('question'), str))
        and (record.get('summary') is None or isinstance(record.get('summary'), str))
        and isinstance(record.get('nodes'), list)
        and len(record['nodes']) <= MAX_NODES
        and all(ref(n) for n in record['nodes'])
        and isinstance(record.get('hops'), list)
        and len(record['hops']) <= MAX_EDGES
        and all(isinstance(h, dict) and isinstance(h.get('edge_type'), str) and ref(h.get('from')) and ref(h.get('to')) for h in record['hops'])
        and isinstance(record.get('hints'), list)
        and all(isinstance(h, dict) and isinstance(h.get('hint'), str) for h in record['hints'])
        and isinstance(record.get('time_order', {}), dict)
    )


def _summary_fields(source: dict) -> dict | None:
    """The rendered summary of an action_check record or payload, or None when
    those fields are not a well-formed summary."""
    overall = source.get('overall')
    scope_id = source.get('scope_id')
    checked_at = source.get('checked_at')
    target = source.get('target')
    if (
        overall not in ('pass', 'fail', 'unknown')
        or not isinstance(scope_id, str)
        or not isinstance(checked_at, str)
        or not isinstance(target, dict)
    ):
        return None
    new_pod = source.get('new_pod')
    return {
        'scope_id': scope_id,
        'overall': overall,
        'checked_at': checked_at,
        'target': {key: target.get(key) for key in ('kind', 'namespace', 'name', 'action')},
        'new_pod': new_pod if isinstance(new_pod, str) else None,
    }


def _verified_summary(data: bytes, filename: str, notes: list[str]) -> dict | None:
    """The summary rendered from the bytes whose digest just passed, or None
    when those bytes are not a usable action_check payload."""
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        payload = None
    if not isinstance(payload, dict) or payload.get('record') != 'action_check':
        notes.append(f'{filename}: verified bytes are not an action_check record; unverified')
        return None
    if payload.get('schema_version') not in SUPPORTED_SCHEMA_VERSIONS:
        notes.append(f'{filename}: unsupported record version; unverified')
        return None
    summary = _summary_fields(payload)
    if summary is None:
        notes.append(f'{filename}: verified payload carries no usable summary; unverified')
    return summary


def _action_checks(directory: Path, policy: list[dict], notes: list[str]) -> list[dict]:
    """Read recorded ``action_check`` entries from ``policy.jsonl``.

    A line's summary is only ``verified`` when the ``action_check_NNNN.json``
    file it names hashes to the recorded digest *and* says the same thing: the
    values shown come from those checked bytes, never from the summary alone.
    A summary edited while the protected file and its digest stayed put reads
    ``modified`` and shows the payload's values.
    """
    out: list[dict] = []
    for record in policy:
        if record.get('record') != 'action_check':
            continue
        shown = _summary_fields(record)
        if shown is None:
            notes.append('policy.jsonl: corrupt action_check; skipped')
            continue
        filename = record.get('check_file')
        digest = record.get('check_sha256')
        verification = 'unverified'
        if isinstance(filename, str) and ACTION_CHECK_FILE.fullmatch(filename) and isinstance(digest, str):
            try:
                data = _read(directory, filename, MAX_JSON_BYTES)
            except Exception:
                notes.append(f'{filename}: missing or unsafe; unverified')
            else:
                if hashlib.sha256(data).hexdigest() != digest:
                    notes.append(f'{filename}: digest mismatch; unverified')
                else:
                    verified = _verified_summary(data, filename, notes)
                    if verified is None:
                        pass  # unverified note already recorded
                    elif verified == shown:
                        verification = 'verified'
                    else:
                        verification = 'modified'
                        notes.append(
                            f'{filename}: policy summary does not match the verified payload; '
                            'showing the payload'
                        )
                        shown = verified
        else:
            notes.append('policy.jsonl: action_check missing file or digest; unverified')
        out.append({
            **shown,
            'check_file': filename if isinstance(filename, str) else None,
            'check_sha256': digest if isinstance(digest, str) else None,
            'verification': verification,
        })
    return out


def _metadata(directory: Path) -> tuple[dict, list[dict], list[dict]]:
    notes: list[str] = []
    answers = []
    for record in _records(directory, 'answers.jsonl', notes, lines=True):
        if _valid_answer(record):
            answers.append(record)
        else:
            notes.append('answers.jsonl: corrupt answer; skipped')
    sessions = _records(directory, 'session.json', notes)
    checked_records = _records(directory, 'checked.json', notes)
    checked = checked_records[0] if checked_records else None
    if checked is not None and (
        checked.get('record') != 'checked'
        or not isinstance(checked.get('node_counts'), dict)
        or not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in checked['node_counts'].values())
        or not isinstance(checked.get('tool_calls'), list)
        or not all(isinstance(t, dict) and isinstance(t.get('server'), str) and isinstance(t.get('tool'), str) and isinstance(t.get('count'), int) and t['count'] >= 0 for t in checked['tool_calls'])
    ):
        notes.append('checked.json: corrupt counts; skipped')
        checked = None
    policy = _records(directory, 'policy.jsonl', notes, lines=True)
    refusals = [r for r in policy if r.get('record') == 'write_refused']
    action_checks = _action_checks(directory, policy, notes)
    session = sessions[0] if sessions else {}
    started = (checked or {}).get('started_at') or session.get('reset_at')
    if not started and answers:
        started = answers[0].get('session_started_at')
    if not isinstance(started, str):
        started = datetime.fromtimestamp(directory.stat().st_mtime, UTC).isoformat().replace('+00:00', 'Z')
    ended = (checked or {}).get('ended_at')
    summary = {
        'run_id': directory.name,
        'started_at': started,
        'ended_at': ended if isinstance(ended, str) else None,
        'reason': session.get('reason') if isinstance(session.get('reason'), str) else None,
        'questions': [a.get('question') for a in answers],
        'answer_count': len(answers),
        'path_count': sum(a['found'] or bool(a.get('partial')) for a in answers),
        'partial_count': sum(bool(a.get('partial')) for a in answers),
        'hints_count': sum(len(a['hints']) for a in answers),
        'refused_call_count': len(refusals),
        'action_checks': action_checks,
        'checked': checked,
        'timing': read_run_timing(directory, notes),
        'notes': list(dict.fromkeys(notes)),
    }
    return summary, answers, refusals


def list_incidents(root: str | Path) -> dict:
    notes = []
    candidates = []
    try:
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries):
                if index >= MAX_SCAN:
                    notes.append('Run scan limit reached; remaining entries skipped')
                    break
                if RUN_ID.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                    candidates.append((entry.stat(follow_symlinks=False).st_mtime, Path(entry.path)))
    except FileNotFoundError:
        return {'incidents': [], 'notes': []}
    candidates.sort(reverse=True)
    if len(candidates) > MAX_RUNS:
        notes.append('Run limit reached; older directories skipped')
    summaries = []
    for _, directory in candidates[:MAX_RUNS]:
        try:
            summary, _, _ = _metadata(directory)
            summaries.append(summary)
        except OSError:
            notes.append(f'{directory.name}: unavailable; skipped')
    summaries.sort(key=lambda s: (s['started_at'], s['run_id']), reverse=True)
    return {'incidents': summaries, 'notes': notes}


def _path_snapshot(data: bytes, answer: dict, run_id: str) -> dict:
    # Parse the exact bytes whose digest passed, even if a run file is replaced.
    with tempfile.TemporaryDirectory(prefix='karto-incident-') as tmp:
        path = Path(tmp) / 'path.rl'
        path.write_bytes(data)
        db = relate.connect(str(path), read_only=True)
        try:
            nodes = db.execute(
                f'MATCH (n) RETURN labels(n) AS labels, properties(n) AS props LIMIT {MAX_NODES + 1}'
            ).fetchall()
            edges = db.execute(f'''
                MATCH (a)-[r]->(b)
                RETURN type(r) AS type, labels(a)[0] AS from, a.key AS from_key,
                       labels(b)[0] AS to, b.key AS to_key, properties(r) AS props
                LIMIT {MAX_EDGES + 1}
            ''').fetchall()
        finally:
            db.close()
    if len(nodes) > MAX_NODES or len(edges) > MAX_EDGES:
        raise ValueError('graph limit')
    visible = [{'labels': n['labels'], 'props': n['props']} for n in nodes if n['labels'] and n['labels'][0] != 'LedgerMeta']
    links = [{
        'type': e['type'], 'from': {'type': e['from'], 'key': e['from_key']},
        'to': {'type': e['to'], 'key': e['to_key']}, 'props': e['props'],
    } for e in edges]
    identities = {(n['labels'][0], n['props'].get('key')) for n in visible}
    if not all((n['type'], n['key']) in identities for n in answer['nodes']):
        raise ValueError('answer does not match path store')
    edge_ids = {(e['type'], e['from']['type'], e['from']['key'], e['to']['type'], e['to']['key']) for e in links}
    if not all((h['edge_type'], h['from']['type'], h['from']['key'], h['to']['type'], h['to']['key']) in edge_ids for h in answer['hops']):
        raise ValueError('answer does not match path store')
    return {
        'schema_version': SCHEMA_VERSION, 'session_id': run_id,
        'nodes': visible, 'edges': links, 'node_count': len(visible), 'edge_count': len(links),
        'last_answer': answer, 'truncated': answer.get('truncated', False), 'join_stats': {},
        'fix_scope': None,
    }


def read_incident(root: str | Path, run_id: str) -> dict:
    if not RUN_ID.fullmatch(run_id):
        raise ValueError('invalid run ID')
    directory = Path(root) / run_id
    if directory.is_symlink() or not directory.is_dir():
        raise FileNotFoundError('incident not found')
    summary, answers, refusals = _metadata(directory)
    details = []
    path_count = total = 0
    for answer in answers:
        snapshot = None
        verification = 'no_path'
        if answer['found'] or answer.get('partial'):
            verification = 'unverified'
            filename = answer.get('path_subgraph_file')
            digest = answer.get('path_subgraph_sha256')
            try:
                if not isinstance(filename, str) or not PATH_FILE.fullmatch(filename):
                    raise ValueError('invalid path filename')
                if path_count >= MAX_PATHS:
                    raise ValueError('path count limit')
                path_count += 1
                data = _read(directory, filename, min(MAX_PATH_BYTES, MAX_PATH_TOTAL - total))
                total += len(data)
                if not isinstance(digest, str) or hashlib.sha256(data).hexdigest() != digest:
                    summary['notes'].append(f'{filename}: digest mismatch; unverified')
                else:
                    snapshot = _path_snapshot(data, answer, run_id)
                    verification = 'verified'
            except Exception:
                summary['notes'].append('Path file missing, corrupt, unsafe or limit reached; unverified')
        details.append({'answer': answer, 'verification': verification, 'snapshot': snapshot})
    summary['notes'] = list(dict.fromkeys(summary['notes']))
    routes, route_notes = read_run_routes(directory)
    summary['notes'] = list(dict.fromkeys(summary['notes'] + route_notes))
    return {**summary, 'answers': details, 'refused_calls': refusals, 'routes': routes}
