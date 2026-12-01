from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/qoder_stream_json.jsonl"
SHA = "8c5d455e233c7031b76398a2bea58675bb8fce7b"
LINKS = [["Pod:shop/checkout-7f9c", f"ImageTag:{SHA}"], [f"Commit:{SHA}", "PullRequest:101"]]


def load_fixture() -> list[dict]:
    return [json.loads(line) for line in FIXTURE.read_text().splitlines() if line.strip()]


def import_runner():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import eval_qoder
        return eval_qoder
    finally:
        sys.path.pop(0)


def write_truth(tmp_path: Path, endpoint: str = "PullRequest:101") -> None:
    (tmp_path / "questions.yaml").write_text(json.dumps([
        {"id": "l01", "kind": "positive", "question": "Which PR?", "expected_endpoint": endpoint, "true_links": LINKS}]))
    (tmp_path / "true_links.json").write_text(json.dumps({"links": LINKS}))
    (tmp_path / "aliases.json").write_text("{}")


def score(tmp_path: Path) -> dict:
    result = subprocess.run([sys.executable, str(ROOT / "scripts/eval_score.py"), str(tmp_path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return json.loads((tmp_path / "summary.json").read_text())


def test_qoder_events_expands_mcp_call_and_keeps_discovery():
    runner = import_runner()
    normalized, local = runner.qoder_events(load_fixture())
    assert local == []
    names = [b["name"] for e in normalized if e.get("type") == "assistant"
             for b in e["message"]["content"] if b.get("type") == "tool_use"]
    assert names == ["mcp_list", "mcp_get", "mcp__karto__graph_path"]
    call = next(b for e in normalized if e.get("type") == "assistant"
                for b in e["message"]["content"] if b.get("name") == "mcp__karto__graph_path")
    assert call["input"] == {"start": "Pod:shop/checkout-7f9c", "end_type": "PullRequest"}
    assert call["id"] == "call_path"


def test_qoder_events_flags_non_mcp_builtin_tool():
    runner = import_runner()
    events = load_fixture()
    events.insert(4, {"type": "assistant", "message": {"id": "mx", "content": [
        {"type": "tool_use", "id": "call_bash", "name": "Bash", "input": {"command": "cat /etc/passwd"}}]}})
    normalized, local = runner.qoder_events(events)
    assert len(local) == 1 and local[0]["name"] == "Bash"
    assert normalized[4]["message"]["content"][0]["name"] == "Bash"


def test_qoder_audit_requires_model_and_connected_servers():
    runner = import_runner()
    events = load_fixture()
    assert runner.audit_events(events, "proxy") == []
    assert "missing or unexpected model init" in runner.audit_events([{**events[0], "model": "other"}], "proxy")
    disconnected = [{**events[0], "mcp_servers": [{"name": "karto", "status": "disconnected"}]}]
    assert "mcp server not connected: karto" in runner.audit_events(disconnected, "proxy")
    assert "mcp server not connected: github" in runner.audit_events(events, "direct")


def test_qoder_normalised_transcript_scores_like_other_arms(tmp_path):
    runner = import_runner()
    write_truth(tmp_path)
    run_dir = tmp_path / "l01/proxy/run_01"
    run_dir.mkdir(parents=True)
    normalized, local = runner.qoder_events(load_fixture())
    (run_dir / "transcript.jsonl").write_text("\n".join(json.dumps(e) for e in normalized) + "\n")
    (run_dir / "metadata.json").write_text(json.dumps({
        "agent": "qoder", "model": "Qwen4-Max-Preview", "fixture_set": "large", "question_id": "l01",
        "arm": "proxy", "run": 1, "exit_code": 0, "wall_time_seconds": 12.0, "invalid_reasons": [], "local_tool_calls": local}))
    summary = score(tmp_path)
    scored = summary["runs"][0]
    assert scored["endpoint_correct"] is True
    assert scored["invented_links"] == []
    assert scored["invalid"] is False
    assert scored["graph_path_calls"] == 1
    assert scored["tool_calls"] == 3
    assert scored["tokens"] == 0  # qodercli exposes credits, not token counts
    assert scored["model"] == "Qwen4-Max-Preview"
    assert summary["totals"]["proxy"]["correct"] == 1
    assert summary["totals"]["proxy"]["graph_path_calls"] == 1


def test_qoder_runner_dry_run_is_isolated_and_large(tmp_path):
    make_fake_qoder(tmp_path, FAKE_HEADER)
    out = tmp_path / "not-created"
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run([sys.executable, str(ROOT / "scripts/eval_qoder.py"), "--only", "l02",
                             "--arms", "direct", "proxy", "--runs", "1", "--out", str(out), "--dry-run"],
                            capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("-m Qwen4-Max-Preview") == 2
    assert "--tools ''" in result.stdout or '--tools ""' in result.stdout
    assert "--strict-mcp-config" in result.stdout
    assert "--no-session-persistence" in result.stdout
    assert "--config-dir" in result.stdout
    assert "Kargo stage checkout-canary" in result.stdout
    assert "github,kubernetes,grafana" in result.stdout
    assert not out.exists()


def test_qoder_command_joins_mcp_server_names_into_one_value():
    runner = import_runner()
    direct = runner.command("qodercli", "q?", "direct", Path("mcp.json"), Path("cfg"))
    index = direct.index("--allowed-mcp-server-names")
    assert direct[index + 1] == "github,kubernetes,grafana"
    assert direct[direct.index("--tools") + 1] == ""
    proxy = runner.command("qodercli", "q?", "proxy", Path("mcp.json"), Path("cfg"))
    assert proxy[proxy.index("--allowed-mcp-server-names") + 1] == "karto"


def make_fake_qoder(tmp_path: Path, body: str) -> Path:
    binary = tmp_path / "qodercli"
    binary.write_text("#!" + sys.executable + "\n" + body)
    binary.chmod(0o700)
    return binary


FAKE_HEADER = f'''import json,os,sys
argv=sys.argv[1:]
if "--version" in argv:
    print("1.1.93-fake"); sys.exit(0)
if "status" in argv:
    print(json.dumps({{"logged_in":True,"version":"1.1.93-fake"}})); sys.exit(0)
FIXTURE={str(FIXTURE)!r}
'''


def run_runner(tmp_path: Path, binary: Path, extra_env: dict, arms: list[str], runs: int = 1):
    out, archive = tmp_path / "out", tmp_path / "archive"
    guard = tmp_path / "guard.sh"
    guard.write_text("#!/bin/bash\necho 'guard: SOTA remaining 5; model stays qmodel_latest_preview'\n")
    guard.chmod(0o700)
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
           "KARTO_QODER_GUARD": str(guard), **extra_env}
    command = [sys.executable, str(ROOT / "scripts/eval_qoder.py"), "--only", "l01",
               "--arms", *arms, "--runs", str(runs), "--out", str(out), "--archive", str(archive)]
    result = subprocess.run(command, capture_output=True, text=True, env=env)
    return result, out, archive


def test_qoder_runner_end_to_end_saves_normalised_transcript(tmp_path):
    make_fake_qoder(tmp_path, FAKE_HEADER + "sys.stdout.write(open(FIXTURE).read()); sys.exit(0)\n")
    result, out, archive = run_runner(tmp_path, tmp_path / "qodercli", {}, ["proxy"])
    assert result.returncode == 0, result.stderr
    meta = json.loads((archive / "l01/proxy/run_01/metadata.json").read_text())
    assert meta["model"] == "Qwen4-Max-Preview" and meta["agent"] == "qoder"
    assert meta["invalid_reasons"] == [] and meta["local_tool_calls"] == []
    assert meta["total_credits"] == 0.21 and meta["quota_error"] is False
    assert meta["guard"]["sota_remaining"] == 5
    assert not Path(meta["config_dir"]).exists()  # isolated config cleaned up
    normalized = [json.loads(l) for l in (archive / "l01/proxy/run_01/transcript.jsonl").read_text().splitlines()]
    names = [b["name"] for e in normalized if e.get("type") == "assistant"
             for b in e["message"]["content"] if b.get("type") == "tool_use"]
    assert "mcp__karto__graph_path" in names
    assert (archive / "manifest.json").exists()
    assert json.loads((archive / "manifest.json").read_text())["model"] == "Qwen4-Max-Preview"
    assert json.loads((archive / "postflight.json").read_text())["guard"]["sota_remaining"] == 5
    # The frozen scorer reads the saved archive (frozen l01 truth) unchanged.
    summary = score(archive)
    assert summary["runs"][0]["endpoint_correct"] is True
    assert summary["runs"][0]["graph_path_calls"] == 1


def test_qoder_runner_marks_non_mcp_tool_invalid(tmp_path):
    events = load_fixture()
    events.insert(4, {"type": "assistant", "message": {"id": "mx", "content": [
        {"type": "tool_use", "id": "call_bash", "name": "Bash", "input": {"command": "ls"}}]}})
    transcript = tmp_path / "non_mcp.jsonl"
    transcript.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    make_fake_qoder(tmp_path, FAKE_HEADER + f"sys.stdout.write(open({str(transcript)!r}).read()); sys.exit(0)\n")
    result, out, archive = run_runner(tmp_path, tmp_path / "qodercli", {}, ["proxy"])
    assert result.returncode == 0, result.stderr
    meta = json.loads((archive / "l01/proxy/run_01/metadata.json").read_text())
    assert "non-MCP tool use" in meta["invalid_reasons"]
    assert len(meta["local_tool_calls"]) == 1
    summary = score(archive)
    assert summary["runs"][0]["invalid"] is True
    assert summary["runs"][0]["endpoint_correct"] is False
    assert summary["totals"]["proxy"]["invalid_runs"] == 1


def test_qoder_runner_quota_stop_is_resumable_and_not_a_wrong_answer(tmp_path):
    body = FAKE_HEADER + '''
if "github,kubernetes,grafana" in argv:
    print(json.dumps({"type":"system","subtype":"init","model":"Qwen4-Max-Preview","mcp_servers":[{"name":"github","status":"connected"},{"name":"kubernetes","status":"connected"},{"name":"grafana","status":"connected"}],"tools":["mcp_call","mcp_get","mcp_list"]}))
    print(json.dumps({"type":"result","subtype":"error","is_error":True,"result":"quota exhausted: insufficient credits","total_credits":0,"usage":{"input_tokens":0,"output_tokens":0}}))
    sys.exit(0)
sys.stdout.write(open(FIXTURE).read()); sys.exit(0)
'''
    make_fake_qoder(tmp_path, body)
    result, out, archive = run_runner(tmp_path, tmp_path / "qodercli", {}, ["direct", "proxy"])
    assert result.returncode == 2, result.stderr
    meta = json.loads((archive / "l01/direct/run_01/metadata.json").read_text())
    assert meta["quota_error"] is True
    assert "quota or credit error" in meta["invalid_reasons"]
    assert (archive / "stop.json").exists()
    assert not (archive / "l01/proxy/run_01/metadata.json").exists()
    before = (archive / "l01/direct/run_01/metadata.json").read_bytes()
    resume, out, archive = run_runner(tmp_path, tmp_path / "qodercli", {}, ["direct", "proxy"])
    assert resume.returncode == 0, resume.stderr
    assert "Skip saved l01 direct 1" in resume.stdout
    assert (archive / "l01/direct/run_01/metadata.json").read_bytes() == before
    assert (archive / "l01/proxy/run_01/metadata.json").exists()
    # The quota run is invalid, so it is never scored as a substantive wrong answer.
    summary = score(archive)
    assert summary["totals"]["direct"]["invalid_runs"] == 1
    assert summary["totals"]["direct"]["runs"] == 0
    assert summary["totals"]["proxy"]["correct"] == 1


def test_qoder_runner_refuses_changed_frozen_inputs(tmp_path):
    make_fake_qoder(tmp_path, FAKE_HEADER + "sys.stdout.write(open(FIXTURE).read()); sys.exit(0)\n")
    result, out, archive = run_runner(tmp_path, tmp_path / "qodercli", {}, ["proxy"])
    assert result.returncode == 0, result.stderr
    manifest = json.loads((archive / "manifest.json").read_text())
    manifest["model"] = "tampered"
    (archive / "manifest.json").write_text(json.dumps(manifest))
    resume, out, archive = run_runner(tmp_path, tmp_path / "qodercli", {}, ["proxy"])
    assert resume.returncode != 0
    assert "cannot resume" in resume.stderr