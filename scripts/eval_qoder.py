#!/usr/bin/env python3
"""Serial, archived, resumable Qoder CLI replay evaluation on the LARGE world.

Modelled on eval_agy.py (archive/resume/isolation contract) and eval_run.py
(shared helpers, large fixture selection, route seeding). The scorer
(eval_score.py) is reused unchanged: qodercli's Claude-compatible stream-json is
normalised here into the same event shape the scorer already reads, so no scorer
logic is forked. qodercli reports credits, not token counts; the four token
fields stay zero and ``total_credits`` is captured per run as the cost signal.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

from eval_run import ROOT, SUFFIX, fixture_digest, mcp_config, replay_config, routes_digest, seed_routes, utc_now, write_json
from eval_score import inventory

MODEL = "Qwen4-Max-Preview"
FIXTURE_SET = "large"
GUARD_PATH = os.environ.get(
    "KARTO_QODER_GUARD",
    os.path.expanduser("~/.claude/projects/-Volumes-Drive-korca-atlassian/tools/qoder-model-guard.sh"),
)
FROZEN = {
    "questions_large.yaml": "2b8d8fed829660e5031c01c5c517d07e0f8b006fe190cf1a1cd802018411219c",
    "true_links_large.json": "fc7e51e3ec050b64c384f9342c4c37aa7fb8a8db1cec705735b4760a98d184a0",
    "aliases_large.json": "4a7c1df7c660f493c339996005c5ea5c52ab1ea91fc358975afd495240a0042f",
}
FIXTURES_LARGE_SHA = "b42756f7907c94104bd6ffd3fb70d4374899ddf0ec80f7dbd6f73e137e7cc7fd"
# Read-only login reuse: these ~/.qoder entries are symlinked into the isolated
# --config-dir so qodercli authenticates without sharing settings.json, history,
# plugins or global MCP configuration. settings.json is deliberately NOT linked.
AUTH_LINKS = (".auth", "installation_id", "umid-cache.json", ".models")
MCP_META_TOOLS = {"mcp_call", "mcp_list", "mcp_get"}
QUOTA_RE = re.compile(
    r"quota|credit|insufficient|balance|exhaust|exceed|usage.{0,20}limit|rate.{0,20}limit|"
    r"too many requests|payment|subscription|out of (?:credits|tokens)|resource.exhausted",
    re.I,
)


def digest(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def guard_reading(timeout: int = 180) -> dict:
    """Run the credit guard by path (never copied). The guard opens an Orca
    terminal and reads /usage, which can take ~70s; it is recorded as context,
    not a Qwen4 gate, so a timeout or failure never aborts the batch. The 'SOTA
    remaining' number is the Sonus/SOTA pool, which Qwen4 does not draw from."""
    path = Path(GUARD_PATH)
    if not path.is_file():
        return {"available": False, "path": str(path)}
    try:
        result = subprocess.run(["bash", str(path)], capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as error:
        return {"available": True, "path": str(path), "error": str(error), "sota_remaining": None}
    match = re.search(r"SOTA remaining\s+(\d+)", result.stdout)
    return {"available": True, "path": str(path), "stdout": result.stdout.strip(),
            "stderr": result.stderr.strip(), "exit": result.returncode,
            "sota_remaining": int(match[1]) if match else None}


def status_reading(binary: str) -> dict:
    try:
        result = subprocess.run([binary, "status", "-o", "json"], capture_output=True, text=True, timeout=30)
        return json.loads(result.stdout)
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError) as error:
        return {"error": str(error)}


def frozen_inputs(binary: str, routes_from: Path | None) -> dict:
    for name, expected in FROZEN.items():
        if digest(ROOT / "eval" / name) != expected:
            raise ValueError(f"frozen input digest mismatch: {name}")
    if fixture_digest(FIXTURE_SET) != FIXTURES_LARGE_SHA:
        raise ValueError("frozen large fixture digest mismatch")
    files = subprocess.check_output(
        ["git", "ls-files", "src", "mappings", "fixtures", "proxy.yaml", "eval/proxy-large.yaml", "pyproject.toml", "uv.lock"],
        cwd=ROOT, text=True).splitlines()
    runtime = hashlib.sha256()
    for rel in sorted(files):
        path = ROOT / rel
        if path.is_file():
            runtime.update(rel.encode() + b"\0" + path.read_bytes())
    version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    return {
        "agent": "qoder", "model": MODEL, "fixture_set": FIXTURE_SET, "prompt_suffix": SUFFIX,
        "questions_sha256": FROZEN["questions_large.yaml"], "true_links_sha256": FROZEN["true_links_large.json"],
        "aliases_sha256": FROZEN["aliases_large.json"], "fixtures_sha256": FIXTURES_LARGE_SHA,
        "runtime_sha256": runtime.hexdigest(), "scorer_sha256": digest(ROOT / "scripts/eval_score.py"),
        "runner_sha256": digest(Path(__file__)), "shared_runner_sha256": digest(ROOT / "scripts/eval_run.py"),
        "qodercli_version": version, "guard_path": str(GUARD_PATH),
        "isolation": "fresh qodercli -p process, empty cwd, isolated --config-dir with only .auth/installation_id/umid-cache/.models symlinked from ~/.qoder for login reuse (settings.json never shared); --tools '' disables all built-in tools; --strict-mcp-config with the arm's servers only; --setting-sources '' loads no user/project settings; --no-session-persistence; every non-MCP tool_use marks the run invalid; qodercli exposes credits not tokens",
        "ordering": "repetition outermost, frozen question order, rotate [direct, proxy, proxy-routes] left by repetition-1; serial; no retries",
        "timeout_seconds": 600,
        "routes_sha256": routes_digest(routes_from) if routes_from else None,
    }


def server_names(arm: str) -> list[str]:
    return ["karto"] if arm in ("proxy", "proxy-routes") else ["github", "kubernetes", "grafana"]


def command(binary: str, question: str, arm: str, config: Path, config_dir: Path) -> list[str]:
    # --allowed-mcp-server-names takes ONE comma-separated value; space-separated
    # names leave only the first allowed and the rest "disconnected".
    return [binary, "--tools", "", "-m", MODEL, "-o", "stream-json", "--no-session-persistence",
            "--config-dir", str(config_dir), "--mcp-config", str(config), "--strict-mcp-config",
            "--allowed-mcp-server-names", ",".join(server_names(arm)), "--setting-sources", "",
            "--dangerously-skip-permissions", "-p", "--", question + SUFFIX]


def qoder_events(events: list[dict]) -> tuple[list[dict], list[dict]]:
    """Normalise qodercli stream-json into the Claude-style shape eval_score.py
    reads. The MCP lazy-loading meta-tool ``mcp_call`` is expanded to the inner
    ``mcp__server__tool`` name so graph_path/tool counts match the other arms.
    ``mcp_list``/``mcp_get`` are MCP discovery (valid). Any other tool name is a
    non-MCP built-in and is returned as a local call so the run is invalid."""
    normalized, local_calls = [], []
    for event in events:
        if event.get("type") == "assistant":
            message = event.get("message", {})
            content = []
            for block in message.get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block.get("name", "")
                    parameters = block.get("input", {}) or {}
                    if name == "mcp_call":
                        inner = parameters.get("toolName", "")
                        block = {**block, "name": inner, "input": parameters.get("arguments", {})}
                        if not inner.startswith("mcp__"):
                            local_calls.append({"name": name, "parameters": parameters})
                    elif name not in MCP_META_TOOLS and not name.startswith("mcp__"):
                        local_calls.append({"name": name, "parameters": parameters})
                content.append(block)
            normalized.append({**event, "message": {**message, "content": content}})
        else:
            normalized.append(event)
    return normalized, local_calls


def audit_events(events: list[dict], arm: str) -> list[str]:
    """Invalid reasons from the raw init/result: model identity and MCP connection."""
    reasons = []
    initial = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    if initial.get("model") != MODEL:
        reasons.append("missing or unexpected model init")
    servers = {row.get("name"): row.get("status") for row in initial.get("mcp_servers", [])}
    for name in server_names(arm):
        if servers.get(name) != "connected":
            reasons.append(f"mcp server not connected: {name}")
    return reasons


def run_one(directory: Path, question: dict, arm: str, number: int, binary: str, routes_from: Path | None, guard: dict) -> dict:
    directory.mkdir(parents=True)
    metadata = {"agent": "qoder", "model": MODEL, "fixture_set": FIXTURE_SET, "question_id": question["id"],
                "arm": arm, "run": number, "started_at": utc_now(), "timeout_seconds": 600,
                "guard": guard, "routes_seeded": 0, "invalid_reasons": [], "local_tool_calls": []}
    with tempfile.TemporaryDirectory(prefix="karto-qoder-") as temporary:
        temporary = Path(temporary)
        work, config_dir = temporary / "work", temporary / "config"
        work.mkdir()
        config_dir.mkdir()
        for item in AUTH_LINKS:
            source = Path.home() / ".qoder" / item
            if source.exists():
                (config_dir / item).symlink_to(source, target_is_directory=source.is_dir())
        evidence = temporary / "evidence"
        config = mcp_config(arm, temporary, FIXTURE_SET)
        write_json(directory / "mcp.json", config)
        replay = replay_config(FIXTURE_SET)
        replay["evidence_root"] = str(evidence)
        (temporary / "proxy.yaml").write_text(yaml.safe_dump(replay, sort_keys=False))
        (directory / "proxy.yaml").write_text(yaml.safe_dump(replay, sort_keys=False))
        if arm == "proxy-routes":
            if routes_from is None:
                raise ValueError("proxy-routes needs --routes-from")
            metadata["routes_from"] = str(routes_from)
            metadata["routes_seeded"] = seed_routes(evidence, routes_from)
        cmd = command(binary, question["question"], arm, directory / "mcp.json", config_dir)
        metadata.update(working_directory=str(work), config_dir=str(config_dir), command=cmd)
        (directory / "prompt.txt").write_text(question["question"] + SUFFIX + "\n")
        env = {key: value for key, value in os.environ.items() if not key.startswith("ORCA_")}
        env["PATH"] = str(ROOT / ".venv/bin") + os.pathsep + "/tmp/mcgp-relate-bin-1.1.0" + os.pathsep + os.environ["PATH"]
        env["KARTO_DATA_DIR"] = str(temporary / "data")
        # Headroom for the 90-run batch (agy runs concurrently): qodercli races
        # MCP startup against a 5s init budget (QODERCLI_MCP_INIT_BUDGET_MS) and
        # a 30s per-server connect timeout (MCP_TIMEOUT). Raise both so a slow
        # cold start under load cannot land a stub "disconnected".
        env["QODERCLI_MCP_INIT_BUDGET_MS"] = "120000"
        env["MCP_TIMEOUT"] = "120000"
        write_json(directory / "started.json", metadata)
        started = time.monotonic()
        metadata.update(timed_out=False, interrupted=False)
        with (directory / "transcript.raw.jsonl").open("w") as stdout, (directory / "stderr.log").open("w") as stderr:
            process = subprocess.Popen(cmd, cwd=work, env=env, stdout=stdout, stderr=stderr, start_new_session=True)
            try:
                process.wait(timeout=600)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                metadata["timed_out"] = isinstance(error, subprocess.TimeoutExpired)
                metadata["interrupted"] = isinstance(error, KeyboardInterrupt)
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        metadata.update(exit_code=process.returncode, finished_at=utc_now(), wall_time_seconds=time.monotonic() - started)
        for name in ("evidence", "data"):
            if (temporary / name).exists():
                shutil.copytree(temporary / name, directory / name, dirs_exist_ok=True)
        events = []
        for line in (directory / "transcript.raw.jsonl").read_text().splitlines():
            try:
                event = json.loads(line)
                if isinstance(event, dict):
                    events.append(event)
            except json.JSONDecodeError:
                pass
        normalized, local_calls = qoder_events(events)
        with (directory / "transcript.jsonl").open("w") as handle:
            for event in normalized:
                handle.write(json.dumps(event) + "\n")
        result = next((e for e in reversed(normalized) if e.get("type") == "result"), {})
        metadata["result_error"] = not result or bool(result.get("is_error")) or result.get("subtype", "success") != "success"
        metadata["total_credits"] = result.get("total_credits")
        metadata["num_turns"] = result.get("num_turns")
        error_text = str(result.get("result", "")) + str(result.get("error", "")) + (directory / "stderr.log").read_text()
        metadata["quota_error"] = bool(metadata["result_error"] and QUOTA_RE.search(error_text))
        metadata["invalid_reasons"].extend(audit_events(events, arm))
        metadata["local_tool_calls"] = local_calls
        if local_calls:
            metadata["invalid_reasons"].append("non-MCP tool use")
        if metadata["quota_error"]:
            metadata["invalid_reasons"].append("quota or credit error")
        write_json(directory / "inventory.json", inventory(normalized))
        write_json(directory / "metadata.json", metadata)
    return metadata


def main() -> int:
    parser = argparse.ArgumentParser(description="Serial, archived, resumable Qoder CLI large-world replay evaluation")
    parser.add_argument("--only", nargs="+")
    parser.add_argument("--arms", nargs="+", choices=("direct", "proxy", "proxy-routes"), default=["direct", "proxy", "proxy-routes"])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--phase", choices=("smoke", "warmup", "scored"), default="smoke")
    parser.add_argument("--routes-from", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.runs < 1 or len(set(args.arms)) != len(args.arms):
        parser.error("positive runs and distinct arms required")
    if "proxy-routes" in args.arms and not args.routes_from:
        parser.error("proxy-routes requires --routes-from (a separate ten-question warmup)")
    if args.routes_from:
        args.routes_from = args.routes_from.expanduser().resolve()
    archive = (args.archive or Path.home() / "mcgp-archive/eval-round3b-qwen4-large" / args.phase).expanduser().resolve()
    out = (args.out or ROOT / "eval/runs/round3b" / args.phase).expanduser().resolve()
    if archive == out or archive.is_relative_to(out) or out.is_relative_to(archive):
        parser.error("archive and worktree mirror must be separate")
    binary = shutil.which("qodercli")
    if not binary:
        parser.error("qodercli is not installed")
    try:
        contract = frozen_inputs(binary, args.routes_from)
    except ValueError as error:
        parser.error(str(error))
    questions = yaml.safe_load((ROOT / "eval/questions_large.yaml").read_text())
    if args.routes_from:
        for question in questions:
            path = args.routes_from / question["id"] / "proxy/run_01/metadata.json"
            if not path.exists():
                parser.error(f"warmup incomplete: {question['id']}")
            metadata = json.loads(path.read_text())
            if metadata.get("exit_code") or metadata.get("result_error") or metadata.get("invalid_reasons") or metadata.get("local_tool_calls"):
                parser.error(f"warmup failed or invalid: {question['id']}")
    if args.only:
        selected = {name for value in args.only for name in value.split(",")}
        if selected - {q["id"] for q in questions}:
            parser.error("unknown question ID")
        questions = [q for q in questions if q["id"] in selected]
    schedule = []
    for number in range(1, args.runs + 1):
        rotation = (number - 1) % len(args.arms)
        arms = args.arms[rotation:] + args.arms[:rotation]
        schedule.extend((question, arm, number) for question in questions for arm in arms)
    if args.dry_run:
        for question, arm, number in schedule:
            print(question["id"], arm, number, shlex.join(command(binary, question["question"], arm, Path("mcp.json"), Path("config"))))
        return 0
    archive.mkdir(parents=True, exist_ok=True)
    manifest_path = archive / "manifest.json"
    if manifest_path.exists():
        saved = json.loads(manifest_path.read_text())
        if any(saved.get(key) != value for key, value in contract.items()):
            parser.error("cannot resume: frozen runtime, runner, scorer, inputs, agent or isolation changed")
        guard = saved.get("guard", {"available": False})
    else:
        guard = guard_reading()
        preflight = {"guard": guard, "qodercli_status": status_reading(binary),
                     "qodercli_version": contract["qodercli_version"]}
        write_json(manifest_path, {**contract, **preflight, "created_at": utc_now(), "phase": args.phase,
                                  "git_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
        for source, target in [("questions_large.yaml", "questions.yaml"), ("true_links_large.json", "true_links.json"), ("aliases_large.json", "aliases.json")]:
            shutil.copy2(ROOT / "eval" / source, archive / target)
    shutil.copytree(archive, out, dirs_exist_ok=True)
    for question, arm, number in schedule:
        directory = archive / question["id"] / arm / f"run_{number:02d}"
        if (directory / "metadata.json").exists():
            print(f"Skip saved {question['id']} {arm} {number}", flush=True)
            continue
        if directory.exists():
            parser.error(f"unfinished attempt preserved at {directory}; will not retry")
        if frozen_inputs(binary, args.routes_from) != contract:
            parser.error("inputs changed before model call")
        print(f"Run {question['id']} {arm} {number}", flush=True)
        metadata = run_one(directory, question, arm, number, binary, args.routes_from, guard)
        shutil.copytree(directory, out / directory.relative_to(archive), dirs_exist_ok=True)
        print(f"Saved {directory}: exit={metadata['exit_code']} quota={metadata['quota_error']} credits={metadata['total_credits']} invalid={bool(metadata['invalid_reasons'])}", flush=True)
        if metadata["quota_error"] or metadata["exit_code"] or metadata["result_error"] or metadata["interrupted"]:
            write_json(archive / "stop.json", {"at": utc_now(), "directory": str(directory), "quota_error": metadata["quota_error"],
                                               "exit_code": metadata["exit_code"], "result_error": metadata["result_error"],
                                               "guard": metadata["guard"],
                                               "saved_attempts": len(list(archive.glob("*/*/run_*/metadata.json")))})
            shutil.copy2(archive / "stop.json", out / "stop.json")
            return 2
    postflight = {"finished_at": utc_now(), "guard": guard_reading(), "qodercli_status": status_reading(binary),
                  "saved_attempts": len(list(archive.glob("*/*/run_*/metadata.json")))}
    write_json(archive / "postflight.json", postflight)
    shutil.copy2(archive / "postflight.json", out / "postflight.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())