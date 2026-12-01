#!/usr/bin/env python3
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

from eval_run import ROOT, SUFFIX, mcp_config, replay_config, utc_now, write_json
from eval_score import agy_capture_local_targets, agy_events, inventory

MODEL = "gemini-4-neon-high"
FROZEN = {
    "questions.yaml": "95c3d1c79c726673de98317329ee4c1efb28ad1ce7ed9e3f0ca416ae72f8f2be",
    "true_links.json": "ef7870c243dcf2c3bea317c38bc530952319c16c6bf47b365815b13c0af71b74",
}
SETTINGS = {"permissions": {"deny": ["command(*)", f"read_file({ROOT})"]}}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tree_digest(paths: list[Path], base: Path) -> str:
    value = hashlib.sha256()
    for path in sorted(paths):
        if path.is_file():
            value.update(str(path.relative_to(base)).encode() + b"\0" + path.read_bytes())
    return value.hexdigest()


def frozen_inputs(binary: str, routes_from: Path | None) -> dict:
    for name, expected in FROZEN.items():
        if digest(ROOT / "eval" / name) != expected:
            raise ValueError(f"frozen input digest mismatch: {name}")
    files = subprocess.check_output(["git", "ls-files", "src", "mappings", "fixtures", "proxy.yaml", "pyproject.toml", "uv.lock"], cwd=ROOT, text=True).splitlines()
    return {
        "agent": "agy", "model": MODEL, "prompt_suffix": SUFFIX,
        "questions_sha256": FROZEN["questions.yaml"], "true_links_sha256": FROZEN["true_links.json"],
        "aliases_sha256": digest(ROOT / "eval/aliases_small.json"),
        "runtime_sha256": tree_digest([ROOT / p for p in files], ROOT),
        "scorer_sha256": digest(ROOT / "scripts/eval_score.py"),
        "runner_sha256": digest(Path(__file__)), "shared_runner_sha256": digest(ROOT / "scripts/eval_run.py"),
        "agy_binary_sha256": digest(Path(binary)), "settings": SETTINGS,
        "routes_sha256": tree_digest(list(routes_from.rglob("*")), routes_from) if routes_from else None,
        "isolation": "fresh process, empty cwd, temporary HOME with arm-only MCP config and Library/Keychains symlink for existing login; no shared agy config/state; builtin tools remain; only schema/result reads and plain read-only ls/head/cat (&& chaining only) on schema paths or empty-cwd listings are valid, every other builtin tool call invalid; targets resolved against the recorded HOME and captured before cleanup",
        "ordering": "repetition outermost, frozen question order, rotate [direct, proxy, proxy-routes] left by repetition-1; serial; no retries",
        "timeout_seconds": 600,
    }


def command(binary: str, question: str) -> list[str]:
    return [binary, "-p", question + SUFFIX, "--model", MODEL, "--disable-slash-commands",
            "--settings", json.dumps(SETTINGS, sort_keys=True), "--dangerously-skip-permissions",
            "--output-format", "stream-json", "--print-timeout", "600s"]


def seed_history(evidence: Path, training: Path) -> list[str]:
    ids = []
    for path in sorted(training.glob("*/proxy/run_01/evidence/*")):
        if path.is_dir() and re.fullmatch(r"[0-9a-f]{32}", path.name):
            shutil.copytree(path, evidence / path.name)
            ids.append(path.name)
    return ids


def run_one(directory: Path, question: dict, arm: str, number: int, binary: str, routes_from: Path | None) -> dict:
    directory.mkdir(parents=True)
    metadata = {"agent": "agy", "model": MODEL, "fixture_set": "small", "question_id": question["id"],
                "arm": arm, "run": number, "started_at": utc_now(), "timeout_seconds": 600,
                "seed_session_ids": [], "invalid_reasons": []}
    evidence = directory / "evidence"
    if arm == "proxy-routes":
        metadata["seed_session_ids"] = seed_history(evidence, routes_from)
    with tempfile.TemporaryDirectory(prefix="karto-agy-") as temporary:
        temporary = Path(temporary)
        home, work = temporary / "home", temporary / "work"
        (home / ".gemini/config").mkdir(parents=True)
        keychains = Path.home() / "Library/Keychains"
        if keychains.is_dir():
            (home / "Library").mkdir()
            (home / "Library/Keychains").symlink_to(keychains, target_is_directory=True)
        work.mkdir()
        config = mcp_config(arm, directory)
        write_json(home / ".gemini/config/mcp_config.json", config)
        write_json(directory / "mcp.json", config)
        replay = replay_config("small")
        replay["evidence_root"] = str(evidence)
        (directory / "proxy.yaml").write_text(yaml.safe_dump(replay, sort_keys=False))
        env = {key: value for key, value in os.environ.items() if not key.startswith(("ORCA_", "ANTIGRAVITY_", "AGY_"))}
        env.update(HOME=str(home), PATH=str(ROOT / ".venv/bin") + os.pathsep + os.environ["PATH"])
        metadata.update(working_directory=str(work), home=str(home), command=command(binary, question["question"]))
        (directory / "prompt.txt").write_text(question["question"] + SUFFIX)
        listing = subprocess.run([binary, "mcp", "list"], cwd=work, env=env, capture_output=True, text=True, timeout=30, check=True)
        (directory / "mcp-list.txt").write_text(listing.stdout + listing.stderr)
        write_json(directory / "started.json", metadata)
        started = time.monotonic()
        metadata.update(timed_out=False, interrupted=False)
        with (directory / "transcript.jsonl").open("w") as stdout, (directory / "stderr.log").open("w") as stderr:
            process = subprocess.Popen(metadata["command"], cwd=work, env=env, stdout=stdout, stderr=stderr, start_new_session=True)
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
        events = []
        for line in (directory / "transcript.jsonl").read_text().splitlines():
            try:
                event = json.loads(line)
                if isinstance(event, dict):
                    events.append(event)
            except json.JSONDecodeError:
                pass
        resolved_targets = agy_capture_local_targets(events, cwd=work)
        normalized, local_calls = agy_events(events, home=home, cwd=work, resolved_targets=resolved_targets)
        result = next((event for event in reversed(normalized) if event.get("type") == "result"), {})
        metadata["result_error"] = not result or bool(result.get("is_error"))
        error_text = str(result.get("error", "")) + (directory / "stderr.log").read_text()
        metadata["quota_error"] = bool(re.search(r"quota.{0,40}(?:exhaust|exceed|limit|reach)|resource.exhausted|usage.limit|rate.limit", error_text, re.I))
        initial = next((event.get("init", {}) for event in events if event.get("event") == "init"), {})
        if initial.get("model") != MODEL:
            metadata["invalid_reasons"].append("missing or unexpected model init")
        metadata["local_file_targets"] = resolved_targets
        metadata["local_tool_calls"] = local_calls
        write_json(directory / "inventory.json", inventory(events))
        write_json(directory / "metadata.json", metadata)
    return metadata


def main() -> int:
    parser = argparse.ArgumentParser(description="Serial, archived, resumable agy replay evaluation")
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
    archive = (args.archive or Path.home() / "mcgp-archive/eval-round3" / args.phase).expanduser().resolve()
    out = (args.out or ROOT / "eval/runs/round3" / args.phase).expanduser().resolve()
    if archive == out or archive.is_relative_to(out) or out.is_relative_to(archive):
        parser.error("archive and worktree mirror must be separate")
    binary = shutil.which("agy")
    if not binary:
        parser.error("agy is not installed")
    try:
        contract = frozen_inputs(binary, args.routes_from)
    except ValueError as error:
        parser.error(str(error))
    questions = yaml.safe_load((ROOT / "eval/questions.yaml").read_text())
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
            print(question["id"], arm, number, shlex.join(command(binary, question["question"])))
        return 0
    archive.mkdir(parents=True, exist_ok=True)
    manifest_path = archive / "manifest.json"
    if manifest_path.exists():
        saved = json.loads(manifest_path.read_text())
        if any(saved.get(key) != value for key, value in contract.items()):
            parser.error("cannot resume: frozen runtime, runner, scorer, inputs, agent or isolation changed")
    else:
        write_json(manifest_path, {**contract, "created_at": utc_now(), "phase": args.phase,
                                  "git_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
        for source, target in [("questions.yaml", "questions.yaml"), ("true_links.json", "true_links.json"), ("aliases_small.json", "aliases.json")]:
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
        metadata = run_one(directory, question, arm, number, binary, args.routes_from)
        shutil.copytree(directory, out / directory.relative_to(archive), dirs_exist_ok=True)
        print(f"Saved {directory}: exit={metadata['exit_code']} quota={metadata['quota_error']} invalid={bool(metadata['invalid_reasons'] or metadata['local_tool_calls'])}", flush=True)
        if metadata["quota_error"] or metadata["exit_code"] or metadata["result_error"] or metadata["interrupted"]:
            write_json(archive / "stop.json", {"at": utc_now(), "directory": str(directory), "quota_error": metadata["quota_error"],
                                               "saved_attempts": len(list(archive.glob("*/*/run_*/metadata.json")))})
            shutil.copy2(archive / "stop.json", out / "stop.json")
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
