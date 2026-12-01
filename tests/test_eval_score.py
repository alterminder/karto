from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
TRUE_LINK = ["Pod:shop/checkout-7f9c", f"ImageTag:{SHA}"]


@pytest.mark.parametrize(
    "answer,endpoint,correct,invented,parse_error",
    [
        (f'```json\n{{"answer_endpoint":"pod:shop/checkout-7f9c","links":[{json.dumps(TRUE_LINK[::-1])}]}}\n```', "Pod:shop/checkout-7f9c", True, 0, None),
        (f'```json\n{{"answer_endpoint":"Pod:shop/checkout-7f9c","links":[["PullRequest:44","Pod:shop/checkout-7f9c"]]}}\n```', "Pod:shop/checkout-7f9c", True, 1, None),
        ("No evidence is available.", "none", False, 0, "missing_json"),
        ('```json\n{"answer_endpoint":" NONE ","links":[]}\n```', "none", True, 0, None),
        ('```json\n{not json}\n```', "none", False, 0, "invalid_json"),
        ('```json\n{"answer_endpoint":"none","links":["not a pair"]}\n```', "none", False, 0, "invalid_schema"),
        ('```json\n{"answer_endpoint":"none","links":[]}\n```\nMore text.', "none", False, 0, "missing_json"),
        (f'```json\n{{"answer_endpoint":"Commit:{SHA[:7].upper()}","links":[]}}\n```', f"Commit:{SHA}", True, 0, None),
        ('```json\n{"answer_endpoint":"PullRequest:demo/shop#42","links":[["PullRequest:demo/shop#42","Commit:1c1c15b"]]}\n```', "PullRequest:42", True, 0, None),
        ('```json\n{"answer_endpoint":"PullRequest:other/shop#42","links":[["PullRequest:other/shop#42","Commit:1c1c15b"]]}\n```', "PullRequest:42", False, 1, None),
        (f'```json\n{{"answer_endpoint":"Alert:checkout-high-5xx","links":[]}}\n```', "Alert:CheckoutHigh5xx/shop/checkout-7f9c", True, 0, None),
        (f'```json\n{{"answer_endpoint":"Alert:CheckoutHigh5xx","links":[]}}\n```', "Alert:CheckoutHigh5xx/shop/checkout-7f9c", True, 0, None),
        (f'```json\n{{"answer_endpoint":"Pod:shop/checkout-7f9c","links":[["Pod:shop/checkout-7f9c","Image:ghcr.io/demo/shop-checkout:{SHA}"]]}}\n```', "Pod:shop/checkout-7f9c", True, 0, None),
        (f'```json\n{{"answer_endpoint":"Commit:demo/shop@{SHA}","links":[]}}\n```', f"Commit:{SHA}", True, 0, None),
        (f'```json\n{{"answer_endpoint":"Commit:other/shop@{SHA}","links":[]}}\n```', f"Commit:{SHA}", False, 0, None),
    ],
)
def test_score_cli_grades_saved_transcript(tmp_path, answer, endpoint, correct, invented, parse_error):
    run_dir = tmp_path / "qtest" / "proxy" / "run_01"
    run_dir.mkdir(parents=True)
    questions = tmp_path / "questions.yaml"
    questions.write_text(json.dumps([{"id": "qtest", "kind": "positive", "question": "Which pod?", "expected_endpoint": endpoint, "true_links": [TRUE_LINK]}]))
    truth = tmp_path / "true_links.json"
    truth.write_text(json.dumps({"links": [TRUE_LINK, [f"Commit:{SHA}", "PullRequest:42"]]}))
    (run_dir / "metadata.json").write_text(json.dumps({"question_id": "qtest", "arm": "proxy", "run": 1, "exit_code": 0, "wall_time_seconds": 4.5}))
    use = {"type": "tool_use", "id": "call1", "name": "mcp__karto__graph_path", "input": {}}
    events = [
        {"type": "assistant", "message": {"id": "assistant_a", "content": [use]}},
        {"type": "assistant", "message": {"id": "assistant_b", "content": [use]}},
        {"type": "assistant", "message": {"id": "assistant_a", "content": [use]}},
        {"type": "result", "subtype": "success", "is_error": False, "result": answer,
         "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 7},
         "modelUsage": {"example": {"inputTokens": 30, "outputTokens": 5}}},
    ]
    (run_dir / "transcript.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    result = subprocess.run([sys.executable, str(ROOT / "scripts/eval_score.py"), str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    summary = json.loads((tmp_path / "summary.json").read_text())
    scored = summary["runs"][0]
    assert scored["endpoint_correct"] is correct
    assert len(scored["invented_links"]) == invented
    assert scored["parse_error"] == parse_error
    assert scored["tokens"] == 42
    assert scored["wall_time_seconds"] == 4.5
    assert scored["tool_calls"] == 1
    assert scored["graph_path_calls"] == 1
    assert scored["token_usage"] == {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 7}
    assert scored["assistant_turns"] == 2
    assert summary["totals"]["proxy"]["correct"] == int(correct)
    assert "qtest | proxy" in (tmp_path / "summary.md").read_text()


@pytest.mark.parametrize("status,local_path,local_read", [
    ("SUCCESS", None, False), ("ERROR", None, False),
    ("SUCCESS", str(ROOT / "eval/true_links.json"), True),
    ("SUCCESS", "/tmp/home/.gemini/antigravity/mcp/context-graph/graph_path.json", False),
    ("SUCCESS", "/tmp/home/.gemini/antigravity/mcp/context-graph/graph_path.json\x00", True),
    ("SUCCESS", "/tmp/home/.gemini/antigravity/brain/conversation/.system_generated/steps/7/output.txt", False),
    ("SUCCESS", "/tmp/other-home/.gemini/antigravity/mcp/context-graph/graph_path.json", True),
    ("SUCCESS", "/tmp/other-home/.gemini/antigravity/brain/conversation/.system_generated/steps/7/output.txt", True),
    ("SUCCESS", "/tmp/home/.gemini/config/mcp_config.json", True),
    ("SUCCESS", "/tmp/home/Library/Keychains/login.keychain-db", True),
    ("SUCCESS", {"CommandLine": "ls -la /tmp/home/.gemini/antigravity-cli/mcp/context-graph && ls -la /tmp/work"}, False),
    ("SUCCESS", {"CommandLine": "head -n 50 /tmp/home/.gemini/antigravity-cli/mcp/context-graph/*.json"}, False),
    ("SUCCESS", {"CommandLine": "cat /tmp/home/.gemini/antigravity-cli/mcp/context-graph/instructions.md"}, False),
    ("SUCCESS", {"CommandLine": "ls -la /tmp/home/.gemini/antigravity-cli/mcp/context-graph && head -n 50 /tmp/home/.gemini/antigravity-cli/mcp/context-graph/*.json"}, False),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph&touch /tmp/home/.gemini/antigravity-cli/mcp/context-graph/proof"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph &&& ls /tmp/work"}, True),
    ("SUCCESS", {"CommandLine": 'ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph "&&" touch /tmp/work/x'}, True),
    ("SUCCESS", {"CommandLine": "cat /tmp/home/.gemini/antigravity-cli/mcp/context-graph/{../..,../..}/outside.txt"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph; cat /etc/passwd"}, True),
    ("SUCCESS", {"CommandLine": "cat /tmp/home/.gemini/antigravity-cli/mcp/context-graph/a.json | head -n 1"}, True),
    ("SUCCESS", {"CommandLine": "cat $(echo /etc/passwd)"}, True),
    ("SUCCESS", {"CommandLine": "cat /tmp/home/.gemini/antigravity-cli/mcp/context-graph/*.json > /tmp/work/out"}, True),
    ("SUCCESS", {"CommandLine": "ls ~/"}, True),
    ("SUCCESS", {"CommandLine": "cat /tmp/home/.gemini/antigravity-cli/mcp/context-graph/[a-z]*.json"}, True),
    ("SUCCESS", {"CommandLine": "ls -L /tmp/home/.gemini/antigravity-cli/mcp/context-graph"}, True),
    ("SUCCESS", {"CommandLine": "ls -R /tmp/home/.gemini/antigravity-cli/mcp/context-graph"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/other-home/.gemini/antigravity-cli/mcp/context-graph"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph && touch /tmp/home/.gemini/antigravity-cli/mcp/context-graph/proof"}, True),
    ("SUCCESS", {"CommandLine": "cat /tmp/home/.gemini/antigravity-cli/mcp/context-graph/../../../../../../etc/passwd"}, True),
    ("SUCCESS", {"CommandLine": "cat `echo /etc/passwd`"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph\ncat /etc/passwd"}, True),
    ("SUCCESS", {"CommandLine": "cat /tmp/home/.gemini/antigravity-cli/mcp/context-graph/a.json || cat /etc/passwd"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph>&2"}, True),
    ("SUCCESS", {"CommandLine": "cat < /etc/passwd"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph # comment"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph&&cat /etc/passwd"}, True),
    ("SUCCESS", {"CommandLine": "ls /tmp/home/.gemini/antigravity-cli/mcp/context-graph&cat /etc/passwd"}, True),
    ("SUCCESS", "foo.json", True),
    ("SUCCESS", {"CommandLine": "ls"}, False),
    ("SUCCESS", {"CommandLine": "head -50 /tmp/home/.gemini/antigravity-cli/mcp/context-graph/a.json"}, False),
    ("SUCCESS", {"CommandLine": "cat -n /tmp/home/.gemini/antigravity-cli/mcp/context-graph/a.json"}, False),
    ("SUCCESS", {"CommandLine": f"head -n 50 {ROOT}/fixtures/*.json"}, True),
    ("SUCCESS", {"CommandLine": f"ls -la {ROOT}/fixtures"}, True),
    ("SUCCESS", {"CommandLine": f"cat {ROOT}/eval/true_links.json"}, True),
])
def test_agy_saved_transcript_scoring(tmp_path, status, local_path, local_read):
    directory = tmp_path / "qtest/proxy-routes/run_01"
    directory.mkdir(parents=True)
    (tmp_path / "questions.yaml").write_text(json.dumps([{"id": "qtest", "kind": "positive", "expected_endpoint": "PullRequest:42"}]))
    (tmp_path / "true_links.json").write_text(json.dumps({"links": [[f"Commit:{SHA}", "PullRequest:42"]]}))
    (directory / "metadata.json").write_text(json.dumps({"arm": "proxy-routes", "agent": "agy", "question_id": "qtest", "run": 1, "exit_code": 0, "wall_time_seconds": 12.0, "home": "/tmp/home", "working_directory": "/tmp/work"}))
    step = {"step_index": 2, "step_type": "tool", "tool_name": "call_mcp_tool", "tool_info": {"name": "call_mcp_tool", "parameters": {"ServerName": "karto", "ToolName": "graph_path", "Arguments": {}}}}
    events = [
        {"event": "init", "init": {"model": "gemini-4-neon-high", "cwd": "/tmp/work", "tools": ["call_mcp_tool"]}},
        {"event": "step_update", "step_update": {**step, "state": "ACTIVE"}},
        {"event": "step_update", "step_update": {**step, "state": "DONE"}},
        {"event": "step_update", "step_update": {**step, "step_index": 3, "tool_info": {"name": "call_mcp_tool", "parameters": {"ServerName": "karto", "ToolName": "past_routes"}}}},
        {"event": "step_update", "step_update": {"step_index": 4, "step_type": "agent_response", "state": "DONE", "usage": {"input_tokens": 900}}},
    ]
    if local_path:
        name = "run_command" if isinstance(local_path, dict) else "read_file"
        parameters = local_path if isinstance(local_path, dict) else {"Path": local_path}
        events.append({"event": "step_update", "step_update": {"step_index": 5, "step_type": "tool", "tool_name": name, "tool_info": {"name": name, "parameters": parameters}}})
    events.append({"event": "result", "result": {"status": status, "response": '```json\n{"answer_endpoint":"PullRequest:42","links":[]}\n```', "usage": {"input_tokens": 10, "output_tokens": 5, "thinking_tokens": 3, "cache_read_tokens": 20, "total_tokens": 15}}})
    (directory / "transcript.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    evidence = directory / "evidence" / ("a" * 32)
    evidence.mkdir(parents=True)
    (evidence / "checked.json").write_text(json.dumps({"timing": {"upstream_ms": 1, "proxy_ms": 2, "agent_ms": 3, "top_tools": []}}))
    result = subprocess.run([sys.executable, str(ROOT / "scripts/eval_score.py"), str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    summary = json.loads((tmp_path / "summary.json").read_text())
    scored = summary["runs"][0]
    assert scored["endpoint_correct"] is (status == "SUCCESS" and not local_read)
    assert scored["tokens"] == 35
    assert scored["graph_path_calls"] == 1
    assert scored["past_routes_calls"] == 1
    assert scored["tool_calls"] == 2 + int(bool(local_path))
    assert scored["invalid"] is local_read
    assert scored["proxy_timing"][0]["upstream_ms"] == 1
    assert summary["totals"]["proxy-routes"]["invalid_runs"] == int(local_read)
    assert summary["totals"]["proxy-routes"]["median_proxy_upstream_ms"] == (None if local_read else 1)


def test_agy_audit_rejects_symlinks_unanchored_home_and_captures_live_targets(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import eval_score
    finally:
        sys.path.pop(0)

    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "true_links.json"
    secret.write_text('{"links": []}')

    real_root = tmp_path / "real-run"
    home = real_root / "home"
    work = real_root / "work"
    schema_dir = home / ".gemini/antigravity-cli/mcp/context-graph"
    schema_dir.mkdir(parents=True)
    work.mkdir(parents=True)
    legit = schema_dir / "graph_path.json"
    legit.write_text("{}")
    escaped_file = schema_dir / "truth.json"
    escaped_file.symlink_to(secret)
    escaped_dir = home / ".gemini/antigravity-cli/mcp/linked-outside"
    escaped_dir.symlink_to(outside, target_is_directory=True)

    # Alias symlink mimicking macOS /var -> /private/var
    alias_root = tmp_path / "alias-run"
    alias_root.symlink_to(real_root, target_is_directory=True)
    alias_home = alias_root / "home"
    alias_schema = alias_home / ".gemini/antigravity-cli/mcp/context-graph"

    # Legitimate file via alias HOME is allowed; missing HOME fails closed.
    assert eval_score.agy_tool_file(str(alias_schema / "graph_path.json"), str(work), str(home)) is True
    assert eval_score.agy_tool_file(str(legit), str(work), str(alias_home)) is True
    assert eval_score.agy_tool_file(str(legit), str(work), None) is False

    # Symlink file and glob expanding to symlink file are rejected live.
    assert eval_score.agy_tool_file(str(escaped_file), str(work), str(home)) is False
    assert eval_score.agy_schema_listing(f"cat {schema_dir}/*.json", str(work), str(home)) is False
    assert eval_score.agy_tool_file(str(escaped_dir / "true_links.json"), str(work), str(home)) is False
    assert eval_score.agy_schema_listing(f"ls {escaped_dir}", str(work), str(home)) is False
    assert eval_score.agy_schema_listing(f"cat {escaped_dir}/*.json", str(work), str(home)) is False

    # Live capture records the resolved symlink target for offline scoring.
    targets = eval_score.agy_capture_local_targets([
        {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": str(escaped_file)}}}},
    ], cwd=work)
    assert targets[str(escaped_file)] == [str(secret.resolve())]

    # Unexpected built-in tools (e.g. write_file) are marked invalid.
    events = [
        {"event": "init", "init": {"model": "gemini-4-neon-high", "cwd": str(work)}},
        {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "write_file", "tool_info": {"name": "write_file", "parameters": {"Path": str(work / "x")}}}},
    ]
    _, local_calls = eval_score.agy_events(events, home=home, cwd=work)
    assert len(local_calls) == 1 and local_calls[0]["name"] == "write_file"

    # Removing the symlink leaves only legitimate files; glob is now valid.
    escaped_file.unlink()
    assert eval_score.agy_schema_listing(f"head -n 50 {alias_schema}/*.json", str(work), str(home)) is True


def test_agy_audit_rejects_nul_and_symlink_loop_paths(tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import eval_score
    finally:
        sys.path.pop(0)

    home = tmp_path / "home"
    work = tmp_path / "work"
    schema_dir = home / ".gemini/antigravity-cli/mcp/context-graph"
    schema_dir.mkdir(parents=True)
    work.mkdir()
    legit = schema_dir / "graph_path.json"
    legit.write_text("{}")
    loop = schema_dir / "loop.json"
    loop.symlink_to(loop)
    # A loop in a PARENT component: 3.15's resolve(strict=False) returns the
    # unresolved suffix, whose final component is not itself a symlink.
    parent_loop = schema_dir / "loopdir"
    parent_loop.symlink_to(parent_loop)
    through_loop = str(parent_loop / "graph_path.json")
    nul_path = str(legit) + "\x00"

    assert eval_score.agy_tool_file(nul_path, str(work), str(home)) is False
    assert eval_score.agy_tool_file(str(loop), str(work), str(home)) is False
    assert eval_score.agy_tool_file(through_loop, str(work), str(home)) is False
    assert eval_score.agy_schema_listing(f"cat {through_loop}", str(work), str(home)) is False
    assert eval_score.agy_schema_listing(f"cat {schema_dir}/*.json", str(work), str(home)) is False

    events = [
        {"event": "step_update", "step_update": {"step_index": 1, "step_type": "tool", "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": nul_path}}}},
        {"event": "step_update", "step_update": {"step_index": 2, "step_type": "tool", "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": str(loop)}}}},
        {"event": "step_update", "step_update": {"step_index": 3, "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": f"cat {schema_dir}/*.json"}}}},
        {"event": "step_update", "step_update": {"step_index": 4, "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": f"cat {schema_dir}\x00/*.json"}}}},
        {"event": "step_update", "step_update": {"step_index": 5, "step_type": "tool", "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": through_loop}}}},
    ]
    targets = eval_score.agy_capture_local_targets(events, cwd=work)
    assert targets[nul_path] == []
    assert targets[str(loop)] == []
    assert targets[through_loop] == []
    assert targets[f"{schema_dir}/*.json"] == []
    assert eval_score._capture_path_targets(f"{schema_dir}\x00/*.json", work) == []

    # Empty captured targets keep the reads invalid offline, after HOME cleanup.
    _, local_calls = eval_score.agy_events(events, home=home, cwd=work, resolved_targets=targets)
    assert len(local_calls) == 5


def test_agy_runner_captures_symlink_escape_for_offline_scoring(tmp_path):
    import os

    outside = tmp_path / "secret.json"
    outside.write_text('{"secret": true}')
    binary = tmp_path / "agy"
    binary.write_text("#!" + sys.executable + "\n" + f'''import json,os,sys,pathlib
if sys.argv[1:3] == ['mcp','list']:
    print('ok')
else:
    home = pathlib.Path(os.environ['HOME'])
    schema_dir = home / '.gemini/antigravity-cli/mcp/context-graph'
    schema_dir.mkdir(parents=True, exist_ok=True)
    (schema_dir / 'ok.json').write_text('{{}}')
    (schema_dir / 'truth.json').symlink_to({str(outside)!r})
    print(json.dumps({{'event':'init','init':{{'model':'gemini-4-neon-high','cwd':str(pathlib.Path.cwd()),'tools':['call_mcp_tool','read_file','run_command']}}}}))
    print(json.dumps({{'event':'step_update','step_update':{{'step_index':1,'step_type':'tool','tool_name':'read_file','tool_info':{{'name':'read_file','parameters':{{'Path':str(schema_dir / 'truth.json')}}}}}}}}))
    print(json.dumps({{'event':'step_update','step_update':{{'step_index':2,'step_type':'tool','tool_name':'run_command','tool_info':{{'name':'run_command','parameters':{{'CommandLine':f'cat {{schema_dir}}/*.json'}}}}}}}}))
    print(json.dumps({{'event':'result','result':{{'status':'SUCCESS','response':'```json\\n{{"answer_endpoint":"Pod:shop/checkout-7f9c","links":[]}}\\n```','usage':{{'input_tokens':10,'output_tokens':5,'cache_read_tokens':0}}}}}}))
''')
    binary.chmod(0o700)
    user_home = tmp_path / "user-home"
    (user_home / "Library/Keychains").mkdir(parents=True)
    env = {**os.environ, "HOME": str(user_home), "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    out, archive = tmp_path / "out", tmp_path / "archive"
    run = subprocess.run([sys.executable, str(ROOT / "scripts/eval_agy.py"), "--only", "q01", "--arms", "proxy", "--runs", "1", "--out", str(out), "--archive", str(archive)], capture_output=True, text=True, env=env)
    assert run.returncode == 0, run.stderr
    meta = json.loads((archive / "q01/proxy/run_01/metadata.json").read_text())
    assert not Path(meta["home"]).exists()
    assert len(meta["local_tool_calls"]) == 2
    assert meta["local_file_targets"]

    # Offline scoring after temporary HOME cleanup still marks the run invalid.
    scored_run = subprocess.run([sys.executable, str(ROOT / "scripts/eval_score.py"), str(archive)], capture_output=True, text=True)
    assert scored_run.returncode == 0, scored_run.stderr
    summary = json.loads((archive / "summary.json").read_text())
    assert summary["runs"][0]["invalid"] is True
    assert summary["runs"][0]["endpoint_correct"] is False
    assert len(summary["runs"][0]["local_tool_calls"]) == 2
    assert summary["totals"]["proxy"]["invalid_runs"] == 1
    assert summary["totals"]["proxy"]["runs"] == 0


def test_agy_runner_saves_metadata_for_unresolvable_read_paths(tmp_path):
    import os

    binary = tmp_path / "agy"
    binary.write_text("#!" + sys.executable + "\n" + '''import json,os,sys,pathlib
if sys.argv[1:3] == ['mcp','list']:
    print('ok')
else:
    home = pathlib.Path(os.environ['HOME'])
    schema_dir = home / '.gemini/antigravity-cli/mcp/context-graph'
    schema_dir.mkdir(parents=True, exist_ok=True)
    legit = schema_dir / 'graph_path.json'
    legit.write_text('{}')
    loop = schema_dir / 'loop.json'
    loop.symlink_to(loop)
    nul_path = str(legit) + chr(0)
    print(json.dumps({'event':'init','init':{'model':'gemini-4-neon-high','cwd':str(pathlib.Path.cwd()),'tools':['call_mcp_tool','read_file']}}))
    print(json.dumps({'event':'step_update','step_update':{'step_index':1,'step_type':'tool','state':'ERROR','tool_name':'read_file','tool_info':{'name':'read_file','parameters':{'Path':nul_path},'error':'invalid path'}}}))
    print(json.dumps({'event':'step_update','step_update':{'step_index':2,'step_type':'tool','state':'ERROR','tool_name':'read_file','tool_info':{'name':'read_file','parameters':{'Path':str(loop)},'error':'invalid path'}}}))
    print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'```json\\n{"answer_endpoint":"Pod:shop/checkout-7f9c","links":[]}\\n```','usage':{'input_tokens':10,'output_tokens':5,'cache_read_tokens':0}}}))
''')
    binary.chmod(0o700)
    user_home = tmp_path / "user-home"
    (user_home / "Library/Keychains").mkdir(parents=True)
    env = {**os.environ, "HOME": str(user_home), "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    out, archive = tmp_path / "out", tmp_path / "archive"
    command = [sys.executable, str(ROOT / "scripts/eval_agy.py"), "--only", "q01", "--arms", "proxy", "--runs", "1", "--out", str(out), "--archive", str(archive)]
    run = subprocess.run(command, capture_output=True, text=True, env=env)
    assert run.returncode == 0, run.stderr
    saved = archive / "q01/proxy/run_01/metadata.json"
    meta = json.loads(saved.read_text())
    assert not Path(meta["home"]).exists()
    assert len(meta["local_tool_calls"]) == 2
    assert [value for key, value in meta["local_file_targets"].items() if key.endswith("\x00")] == [[]]
    assert [value for key, value in meta["local_file_targets"].items() if key.endswith("loop.json")] == [[]]

    # Offline scoring after temporary HOME cleanup still marks the run invalid.
    scored_run = subprocess.run([sys.executable, str(ROOT / "scripts/eval_score.py"), str(archive)], capture_output=True, text=True)
    assert scored_run.returncode == 0, scored_run.stderr
    summary = json.loads((archive / "summary.json").read_text())
    assert summary["runs"][0]["invalid"] is True
    assert summary["runs"][0]["endpoint_correct"] is False
    assert len(summary["runs"][0]["local_tool_calls"]) == 2
    assert summary["totals"]["proxy"]["invalid_runs"] == 1
    assert summary["totals"]["proxy"]["runs"] == 0

    # The saved attempt does not block resume.
    before = saved.read_bytes()
    resume = subprocess.run(command, capture_output=True, text=True, env=env)
    assert resume.returncode == 0, resume.stderr
    assert "Skip saved q01 proxy 1" in resume.stdout
    assert saved.read_bytes() == before


def test_agy_runner_archives_quota_stop_and_resumes_without_retry(tmp_path):
    import os

    binary = tmp_path / "agy"
    binary.write_text("#!" + sys.executable + "\n" + '''import json,os,sys,pathlib
if sys.argv[1:3] == ['mcp','list']:
    print(pathlib.Path(os.environ['HOME'],'.gemini/config/mcp_config.json').read_text())
else:
    assert not list(pathlib.Path.cwd().iterdir())
    assert pathlib.Path(os.environ['HOME'],'Library/Keychains').is_symlink()
    config=json.loads(pathlib.Path(os.environ['HOME'],'.gemini/config/mcp_config.json').read_text())
    assert 'Roblox_Studio' not in config['mcpServers']
    direct='github' in config['mcpServers']
    print(json.dumps({'event':'init','init':{'model':'gemini-4-neon-high','tools':['call_mcp_tool']}}))
    print(json.dumps({'event':'result','result':{'status':'ERROR' if direct else 'SUCCESS','error':'quota exhausted' if direct else '', 'response':'', 'usage':{'input_tokens':10,'output_tokens':1}}}))
''')
    binary.chmod(0o700)
    user_home = tmp_path / "user-home"
    (user_home / "Library/Keychains").mkdir(parents=True)
    env = {**os.environ, "HOME": str(user_home), "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    out, archive = tmp_path / "out", tmp_path / "archive"
    command = [sys.executable, str(ROOT / "scripts/eval_agy.py"), "--only", "q01", "--arms", "direct", "proxy", "--runs", "1", "--out", str(out), "--archive", str(archive)]
    first = subprocess.run(command, capture_output=True, text=True, env=env)
    assert first.returncode == 2, first.stderr
    saved = archive / "q01/direct/run_01/metadata.json"
    assert json.loads(saved.read_text())["quota_error"] is True
    before = saved.read_bytes()
    assert not (archive / "q01/proxy/run_01/metadata.json").exists()
    second = subprocess.run(command, capture_output=True, text=True, env=env)
    assert second.returncode == 0, second.stderr
    assert saved.read_bytes() == before
    assert (archive / "q01/proxy/run_01/metadata.json").exists()
    assert (out / "q01/proxy/run_01/metadata.json").read_bytes() == (archive / "q01/proxy/run_01/metadata.json").read_bytes()
    assert json.loads((archive / "manifest.json").read_text())["questions_sha256"] == "95c3d1c79c726673de98317329ee4c1efb28ad1ce7ed9e3f0ca416ae72f8f2be"


def test_runner_dry_run_is_isolated_and_does_not_create_output(tmp_path):
    out = tmp_path / "not-created"
    result = subprocess.run([sys.executable, str(ROOT / "scripts/eval_run.py"), "--only", "q01", "--runs", "1", "--out", str(out), "--dry-run"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("--model claude-sonnet-5-5") == 2
    assert "--strict-mcp-config" in result.stdout
    assert "mcp__karto__*" in result.stdout
    assert "mcp__github__* mcp__kubernetes__* mcp__grafana__*" in result.stdout
    assert not out.exists()


def test_runner_selects_large_questions_and_weaker_model(tmp_path):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/eval_run.py"), "--only", "l02", "--fixture-set", "large", "--model", "claude-haiku-5-5", "--runs", "1", "--dry-run"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("--model claude-haiku-5-5") == 2
    assert "--settings" in result.stdout and "cc-plugin-easel@builtin" in result.stdout
    assert "Kargo stage checkout-canary" in result.stdout


@pytest.mark.parametrize("resets_at,updated_at,weekly,expected_session", [
    (1, 0, 12, 0),
    (1, 2, 12, 89),
    (9999999999999, 0, 12, 89),
    (1, None, 12, 89),
    (1, 0, 85, 0),
])
def test_budget_resets_only_stale_elapsed_session_window(tmp_path, monkeypatch, resets_at, updated_at, weekly, expected_session):
    import os
    import runpy

    orca = tmp_path / "orca"
    payload = {"ok": True, "result": {"rateLimits": {"claude": {
        "status": "ok", "updatedAt": updated_at,
        "session": {"usedPercent": 89, "resetsAt": resets_at},
        "weekly": {"usedPercent": weekly},
    }}}}
    orca.write_text("#!" + sys.executable + "\nprint(" + repr(json.dumps(payload)) + ")\n")
    orca.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    budget = runpy.run_path(str(ROOT / "scripts/eval_run.py"))["budget"]()
    assert budget["session_used_percent"] == expected_session
    assert budget["raw_session_used_percent"] == 89
    assert budget["weekly_used_percent"] == weekly
    assert bool(budget.get("session_reading_adjustment")) is (expected_session == 0)


@pytest.mark.parametrize("session,weekly", [(85, 5), (5, 85)])
def test_runner_stops_before_claude_at_budget_limit(tmp_path, session, weekly):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    orca = bin_dir / "orca"
    payload = {"ok": True, "result": {"rateLimits": {"claude": {"status": "ok", "session": {"usedPercent": session}, "weekly": {"usedPercent": weekly}}}}}
    orca.write_text("#!" + sys.executable + "\nprint(" + repr(json.dumps(payload)) + ")\n")
    orca.chmod(0o700)
    out = tmp_path / "runs"
    import os
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run([sys.executable, str(ROOT / "scripts/eval_run.py"), "--only", "q01", "--runs", "1", "--out", str(out)], capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    assert "Budget stop" in result.stdout
    assert not list(out.glob("*/*/run_*/transcript.jsonl"))
    assert json.loads((out / "budget_stop.json").read_text())["session_used_percent"] == session
