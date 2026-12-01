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
from datetime import datetime, timezone
from pathlib import Path

import yaml

from eval_score import inventory

ROOT = Path(__file__).resolve().parents[1]
MODEL = "claude-sonnet-5-5"
SUFFIX = '\n\nYour final message must end with a fenced json block {"answer_endpoint": "<Type:key or none>", "links": [["Type:key", "Type:key"], ...]} listing every link the answer claims.'
PLUGIN_SETTINGS = {"enabledPlugins": {name: False for name in (
    "cc-plugin-easel@builtin", "cc-plugin-agents-md@builtin", "cc-plugin-telemetry@builtin",
    "cc-plugin-privacy@builtin", "cc-plugin-plugin-authoring@builtin", "orca-agent-view@inline")}}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)


def budget() -> dict:
    result = subprocess.run(["orca", "account", "list", "--json"], capture_output=True, text=True, timeout=30, check=True)
    account = json.loads(result.stdout)
    limits = account["result"]["rateLimits"]["claude"]
    if not account.get("ok") or limits.get("status") != "ok" or limits.get("error"):
        raise ValueError("Claude quota is unavailable; refusing to run")
    percentages = [limits[window]["usedPercent"] for window in ("session", "weekly")]
    if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100 for value in percentages):
        raise ValueError("Claude quota percentages are invalid; refusing to run")
    quota = {"checked_at": utc_now(), "session_used_percent": percentages[0], "raw_session_used_percent": percentages[0],
             "weekly_used_percent": percentages[1], "updated_at": limits.get("updatedAt"),
             "session_resets_at": limits["session"].get("resetsAt"), "weekly_resets_at": limits["weekly"].get("resetsAt")}
    reset, updated = quota["session_resets_at"], quota["updated_at"]
    if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (reset, updated)) and updated < reset <= time.time() * 1000:
        reset_time = datetime.fromtimestamp(reset / 1000, timezone.utc).isoformat()
        quota["session_used_percent"] = 0
        quota["session_reading_adjustment"] = f"stale reading, window reset at {reset_time}"
        print(quota["session_reading_adjustment"], flush=True)
    return quota


def replay_config(fixture_set: str) -> dict:
    path = ROOT / ("eval/proxy-large.yaml" if fixture_set == "large" else "proxy.yaml")
    replay = yaml.safe_load(path.read_text())
    replay["mappings"] = str((path.parent / replay["mappings"]).resolve())
    for upstream in replay["upstreams"].values():
        cmd = upstream["command"]
        cmd[0] = str(ROOT / ".venv/bin/python")
        if "--fixtures-dir" in cmd:
            index = cmd.index("--fixtures-dir") + 1
            cmd[index] = str((ROOT / cmd[index]).resolve())
    return replay


def mcp_config(arm: str, temporary: Path, fixture_set: str = "small") -> dict:
    if arm in ("proxy", "proxy-routes"):
        return {"mcpServers": {"karto": {"command": "uv", "args": ["run", "--directory", str(ROOT), "karto", "serve", "--stdio", "--no-viewer", "--config", str(temporary / "proxy.yaml"), "--data-dir", str(temporary / "data")]}}}
    replay = replay_config(fixture_set)
    return {"mcpServers": {name: {"command": config["command"][0], "args": config["command"][1:]} for name, config in replay["upstreams"].items()}}


def command(question: str, arm: str, config: Path, model: str = MODEL) -> list[str]:
    globs = "mcp__karto__*" if arm in ("proxy", "proxy-routes") else "mcp__github__* mcp__kubernetes__* mcp__grafana__*"
    return ["claude", "-p", question + SUFFIX, "--model", model, "--mcp-config", str(config), "--strict-mcp-config", "--allowedTools", globs,
            "--tools", "", "--setting-sources", "project", "--settings", json.dumps(PLUGIN_SETTINGS, sort_keys=True), "--no-session-persistence", "--output-format", "stream-json", "--verbose"]


def seed_routes(evidence: Path, training: Path) -> int:
    """Copy each training run's routes.jsonl into the seed evidence root, so
    the proxy's startup routes index (routes.py) sees the training set."""
    count = 0
    for path in sorted(training.rglob("routes.jsonl")):
        if not re.fullmatch(r"[0-9a-f]{32}", path.parent.name):
            continue
        target = evidence / path.parent.name
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target / "routes.jsonl")
        count += 1
    return count


def routes_digest(training: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(training.rglob("routes.jsonl")):
        if re.fullmatch(r"[0-9a-f]{32}", path.parent.name):
            digest.update(path.parent.name.encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def run_one(directory: Path, question: dict, arm: str, number: int, quota: dict, model: str = MODEL, fixture_set: str = "small", routes_from: Path | None = None) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="karto-eval-") as tmp:
        temporary = Path(tmp)
        (temporary / "work").mkdir()
        write_json(directory / "mcp.json", mcp_config(arm, temporary, fixture_set))
        replay = replay_config(fixture_set)
        replay["evidence_root"] = str(temporary / "evidence")
        (temporary / "proxy.yaml").write_text(yaml.safe_dump(replay, sort_keys=False))
        (directory / "proxy.yaml").write_text(yaml.safe_dump(replay, sort_keys=False))
        cmd = command(question["question"], arm, directory / "mcp.json", model)
        (directory / "prompt.txt").write_text(question["question"] + SUFFIX + "\n")
        env = {**os.environ, "PATH": str(ROOT / ".venv/bin") + os.pathsep + os.environ["PATH"]}
        metadata = {"question_id": question["id"], "arm": arm, "run": number, "model": model, "fixture_set": fixture_set, "command": cmd,
                    "started_at": utc_now(), "budget": quota, "working_directory": str(temporary / "work"), "timeout_seconds": 600}
        if arm == "proxy-routes":
            # Cut 9: seed the routes index from a separate training set of
            # runs so tool calls can be measured with and without hints.
            if routes_from is None:
                raise ValueError("proxy-routes needs --routes-from")
            metadata["routes_from"] = str(routes_from)
            metadata["routes_seeded"] = seed_routes(temporary / "evidence", routes_from)
        write_json(directory / "started.json", metadata)
        started = time.monotonic()
        timed_out = interrupted = False
        with (directory / "transcript.jsonl").open("w") as stdout, (directory / "stderr.log").open("w") as stderr:
            process = subprocess.Popen(cmd, cwd=temporary / "work", env=env, stdout=stdout, stderr=stderr, start_new_session=True)
            try:
                process.wait(timeout=600)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                timed_out = isinstance(error, subprocess.TimeoutExpired)
                interrupted = not timed_out
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        metadata.update({"finished_at": utc_now(), "wall_time_seconds": time.monotonic() - started, "exit_code": process.returncode,
                         "timed_out": timed_out, "interrupted": interrupted})
        for name in ("evidence", "data"):
            if (temporary / name).exists():
                shutil.copytree(temporary / name, directory / name, dirs_exist_ok=True)
        events = []
        for line in (directory / "transcript.jsonl").read_text().splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
        write_json(directory / "inventory.json", inventory(events))
        write_json(directory / "metadata.json", metadata)
    return 130 if interrupted else (124 if timed_out else process.returncode)


def fixture_digest(fixture_set: str) -> str:
    directory = ROOT / ("eval/fixtures-large" if fixture_set == "large" else "fixtures")
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*.json")):
        digest.update(str(path.relative_to(directory)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run frozen Claude replay questions; --out resumes a saved batch.")
    parser.add_argument("--only", nargs="+", help="Question IDs, space- or comma-separated")
    parser.add_argument("--arms", nargs="+", choices=("proxy", "proxy-routes", "direct"), default=["proxy", "direct"])
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--model", choices=(MODEL, "claude-haiku-5-5"), default=MODEL)
    parser.add_argument("--fixture-set", choices=("small", "large"), default="small")
    parser.add_argument("--routes-from", type=Path, help="Training runs directory seeding the routes index (proxy-routes arm)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", type=Path, help="Existing directory resumes; saved attempts are never overwritten")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    if "proxy-routes" in args.arms and (args.routes_from is None or not args.routes_from.is_dir()):
        parser.error("--routes-from must name a directory of training runs for the proxy-routes arm")
    suffix = "_large" if args.fixture_set == "large" else ""
    questions_path, truth_path = ROOT / f"eval/questions{suffix}.yaml", ROOT / f"eval/true_links{suffix}.json"
    aliases_path = ROOT / f"eval/aliases_{args.fixture_set}.json"
    questions = yaml.safe_load(questions_path.read_text())
    if args.only:
        only = {name for value in args.only for name in value.split(",")}
        unknown = only - {question["id"] for question in questions}
        if unknown:
            parser.error("unknown question IDs: " + ", ".join(sorted(unknown)))
        questions = [question for question in questions if question["id"] in only]
    out = (args.out or ROOT / "eval/runs" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")).resolve()
    schedule = [(question, arm, number) for number in range(1, args.runs + 1) for question in questions
                for arm in (args.arms if number % 2 else args.arms[::-1])]
    print(f"Runs directory: {out}", flush=True)
    if args.dry_run:
        for question, arm, number in schedule:
            directory = out / question["id"] / arm / f"run_{number:02d}"
            print(f"Skip saved {question['id']} {arm} {number}" if (directory / "metadata.json").exists() else shlex.join(command(question["question"], arm, directory / "mcp.json", args.model)))
        return 0
    if not aliases_path.exists():
        parser.error("freeze the identifier aliases before running")
    manifest = {"model": args.model, "fixture_set": args.fixture_set, "prompt_suffix": SUFFIX, "plugin_settings": PLUGIN_SETTINGS,
                "fixtures_sha256": fixture_digest(args.fixture_set), "scorer_sha256": hashlib.sha256((ROOT / "scripts/eval_score.py").read_bytes()).hexdigest(),
                "routes_from_sha256": routes_digest(args.routes_from) if args.routes_from else None,
                **{name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in (("questions_sha256", questions_path), ("true_links_sha256", truth_path), ("aliases_sha256", aliases_path))}}
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = out / "manifest.json"
    if manifest_path.exists():
        saved = json.loads(manifest_path.read_text())
        if any(saved.get(key) != value for key, value in manifest.items()):
            parser.error("cannot resume: model, isolation, scorer, fixtures or frozen inputs changed")
    else:
        manifest.update({"created_at": utc_now(), "git_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
        write_json(manifest_path, manifest)
        for source, name in ((questions_path, "questions.yaml"), (truth_path, "true_links.json"), (aliases_path, "aliases.json")):
            shutil.copy2(source, out / name)
    finished = 0
    for question, arm, number in schedule:
        directory = out / question["id"] / arm / f"run_{number:02d}"
        if (directory / "metadata.json").exists():
            finished += 1
            print(f"Skip saved {question['id']} {arm} {number}", flush=True)
            continue
        if (directory / "started.json").exists():
            print(f"Interrupted attempt without final metadata at {directory}; refusing to overwrite it.", flush=True)
            return 1
        try:
            quota = budget()
        except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as error:
            write_json(out / "budget_stop.json", {"checked_at": utc_now(), "reason": str(error), "finished": finished})
            print(f"Budget check failed after {finished} saved runs: {error}", flush=True)
            return 1
        if max(quota["session_used_percent"], quota["weekly_used_percent"]) >= 85:
            stop = {**quota, "finished": finished}
            write_json(out / "budget_stop.json", stop)
            with (out / "budget_stops.jsonl").open("a") as handle:
                handle.write(json.dumps(stop) + "\n")
            print(f"Budget stop after {finished} saved runs: {quota}", flush=True)
            return 0
        print(f"Run {question['id']} {arm} {number}; quota {quota['session_used_percent']}% session / {quota['weekly_used_percent']}% weekly", flush=True)
        rc = run_one(directory, question, arm, number, quota, args.model, args.fixture_set, args.routes_from)
        finished += 1
        print(f"Saved {directory} (exit {rc})", flush=True)
        if rc:
            print("Stopped on process failure; inspect stderr.log before resuming.", flush=True)
            return 1
        reference = out / f"inventory_{arm}.json"
        observed = json.loads((directory / "inventory.json").read_text())
        if not reference.exists():
            write_json(reference, observed)
        elif observed != json.loads(reference.read_text()):
            print(f"Inventory drift at {directory}; retaining attempt and trying once more.", flush=True)
            quota = budget()
            if max(quota["session_used_percent"], quota["weekly_used_percent"]) < 85:
                rc = run_one(directory / "inventory_retry", question, arm, number, quota, args.model, args.fixture_set, args.routes_from)
                if rc:
                    return 1
    print(f"Finished: {finished} saved runs in this selection", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
