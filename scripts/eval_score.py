#!/usr/bin/env python3
from __future__ import annotations

import argparse
import errno
import glob
import hashlib
import json
import os
import re
import shlex
from pathlib import Path
from statistics import median

import yaml

ROOT = Path(__file__).resolve().parents[1]
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
FORBIDDEN_SHELL_CHARS = set("$`;|<>{}()~!#\\^=[]")
ALLOWED_SHELL_COMMANDS = {"ls", "/bin/ls", "head", "/usr/bin/head", "cat", "/usr/bin/cat"}


def _resolve_path(path: str | Path, cwd: str | Path | None) -> Path | None:
    text = str(path)
    if not text or ".." in Path(text).parts:
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        if cwd is None:
            return None
        candidate = Path(cwd) / candidate
    try:
        resolved = candidate.resolve(strict=False)
    except (ValueError, OSError, RuntimeError):
        return None
    # Python 3.15's resolve(strict=False) returns unresolved paths for
    # symlink loops (3.12 raised RuntimeError), including loops in parent
    # components, so stat every resolved path: ELOOP rejects the loop on
    # every version, while other errors (a missing offline path) keep the
    # path allowed.
    try:
        os.stat(resolved)
    except OSError as error:
        if error.errno == errno.ELOOP:
            return None
    return resolved


def _glob_matches(pattern: str) -> list[str] | None:
    try:
        return sorted(glob.glob(pattern, recursive=False))
    except (ValueError, OSError):
        return None


def _is_allowed_mcp_path(target: Path, home_resolved: Path | None) -> bool:
    if home_resolved is None:
        return False
    try:
        parts = target.relative_to(home_resolved).parts
    except ValueError:
        return False
    return len(parts) >= 3 and parts[0] == ".gemini" and parts[1] in {"antigravity", "antigravity-cli"} and parts[2] == "mcp"


def _is_allowed_resolved_target(target: Path, cwd_resolved: Path | None, home_resolved: Path | None, *, allow_cwd: bool = True) -> bool:
    if allow_cwd and cwd_resolved is not None and target == cwd_resolved:
        return True
    if _is_allowed_mcp_path(target, home_resolved):
        return True
    if home_resolved is None:
        return False
    try:
        parts = target.relative_to(home_resolved).parts
    except ValueError:
        return False
    return (
        len(parts) == 8
        and parts[0] == ".gemini"
        and parts[1] in {"antigravity", "antigravity-cli"}
        and parts[2] == "brain"
        and bool(parts[3])
        and parts[3] not in {".", ".."}
        and parts[4] == ".system_generated"
        and parts[5] == "steps"
        and parts[6].isdigit()
        and parts[7] == "output.txt"
    )


def _parse_shell_segments(command: str) -> list[tuple[str, list[str]]] | None:
    if not isinstance(command, str) or not command.strip():
        return None
    if any((ord(ch) < 32 and ch != "\t") or ord(ch) == 127 or ch in FORBIDDEN_SHELL_CHARS for ch in command):
        return None
    try:
        lexer = shlex.shlex(command, posix=False, punctuation_chars=True)
        raw_tokens = list(lexer)
    except ValueError:
        return None
    if not raw_tokens:
        return None
    raw_segments: list[list[str]] = [[]]
    for token in raw_tokens:
        if "&" in token:
            if token != "&&":
                return None
            raw_segments.append([])
        else:
            raw_segments[-1].append(token)
    parsed: list[tuple[str, list[str]]] = []
    for raw_segment in raw_segments:
        if not raw_segment:
            return None
        words: list[str] = []
        for raw_token in raw_segment:
            try:
                split = shlex.split(raw_token)
            except ValueError:
                return None
            if len(split) != 1 or not split[0]:
                return None
            words.append(split[0])
        cmd = words[0]
        if cmd not in ALLOWED_SHELL_COMMANDS:
            return None
        paths: list[str] = []
        index = 1
        while index < len(words):
            word = words[index]
            if word == "--":
                paths.extend(words[index + 1 :])
                break
            if word.startswith("-"):
                if cmd in {"ls", "/bin/ls"}:
                    if not re.fullmatch(r"-[la1hAFdtSr]+", word):
                        return None
                elif cmd in {"head", "/usr/bin/head"}:
                    if word in {"-n", "-c"}:
                        if index + 1 >= len(words) or not words[index + 1].isdigit():
                            return None
                        index += 1
                    elif not re.fullmatch(r"-(?:[nc])?\d+", word):
                        return None
                elif cmd in {"cat", "/usr/bin/cat"}:
                    if not re.fullmatch(r"-[nbetsuvAET]+", word):
                        return None
            else:
                paths.append(word)
            index += 1
        parsed.append((cmd, paths))
    return parsed


def _capture_path_targets(word: str, cwd: str | Path | None) -> list[str]:
    if not word or ".." in Path(word).parts:
        return []
    if any(ch in word for ch in "*?"):
        parent = _resolve_path(Path(word).parent, cwd)
        if parent is None:
            return []
        pattern = str(Path(cwd) / word) if (cwd is not None and not Path(word).is_absolute()) else word
        matches = _glob_matches(pattern)
        if matches is None:
            return []
        targets = [str(parent)]
        for match in matches:
            resolved = _resolve_path(match, cwd)
            if resolved is None:
                return []
            targets.append(str(resolved))
        return targets
    resolved = _resolve_path(word, cwd)
    return [str(resolved)] if resolved is not None else []


def agy_capture_local_targets(events: list[dict], cwd: str | Path | None) -> dict[str, list[str]]:
    targets: dict[str, list[str]] = {}
    effective_cwd = cwd or next((event.get("init", {}).get("cwd") for event in events if event.get("event") == "init"), None)
    for event in events:
        if event.get("event") != "step_update":
            continue
        step = event.get("step_update", {})
        if step.get("step_type") != "tool":
            continue
        info = step.get("tool_info", {})
        name = info.get("name", step.get("tool_name", ""))
        parameters = info.get("parameters", {})
        if name in {"read_file", "view_file", "list_dir"}:
            path = str(parameters.get("Path", parameters.get("AbsolutePath", parameters.get("DirectoryPath", ""))))
            if path:
                targets[path] = _capture_path_targets(path, effective_cwd)
        elif name == "run_command":
            segments = _parse_shell_segments(str(parameters.get("CommandLine", "")))
            if segments:
                for _, paths in segments:
                    for word in paths:
                        targets[word] = _capture_path_targets(word, effective_cwd)
    return targets


def agy_tool_file(path: str, cwd: str | Path | None, home: str | Path | None = None, *, resolved_targets: dict[str, list[str]] | None = None) -> bool:
    if not path or ".." in Path(path).parts or any(ch in path for ch in "*?[]"):
        return False
    cwd_resolved = Path(cwd).resolve(strict=False) if cwd is not None else None
    home_resolved = Path(home).resolve(strict=False) if home is not None else None
    target = _resolve_path(path, cwd)
    if target is None or not _is_allowed_resolved_target(target, cwd_resolved, home_resolved, allow_cwd=True):
        return False
    if resolved_targets is not None and path in resolved_targets:
        recorded = resolved_targets[path]
        if not recorded:
            return False
        for item in recorded:
            resolved_item = _resolve_path(item, None)
            if resolved_item is None or not _is_allowed_resolved_target(resolved_item, cwd_resolved, home_resolved, allow_cwd=True):
                return False
    return True


def agy_schema_listing(command: str, cwd: str | Path | None, home: str | Path | None = None, *, resolved_targets: dict[str, list[str]] | None = None) -> bool:
    segments = _parse_shell_segments(command)
    if not segments:
        return False
    cwd_resolved = Path(cwd).resolve(strict=False) if cwd is not None else None
    home_resolved = Path(home).resolve(strict=False) if home is not None else None
    for cmd, paths in segments:
        if not paths:
            if cmd not in {"ls", "/bin/ls"} or cwd_resolved is None:
                return False
            continue
        for word in paths:
            if not word or ".." in Path(word).parts or "**" in Path(word).parts:
                return False
            if any(ch in word for ch in "*?"):
                parent_raw = Path(word).parent
                if any(ch in str(parent_raw) for ch in "*?[]"):
                    return False
                parent = _resolve_path(parent_raw, cwd)
                if parent is None or not _is_allowed_mcp_path(parent, home_resolved):
                    return False
                if resolved_targets is not None and word in resolved_targets:
                    recorded = resolved_targets[word]
                    if not recorded:
                        return False
                    for item in recorded:
                        resolved_item = _resolve_path(item, None)
                        if resolved_item is None or not _is_allowed_mcp_path(resolved_item, home_resolved):
                            return False
                else:
                    pattern = str(Path(cwd) / word) if (cwd is not None and not Path(word).is_absolute()) else word
                    matches = _glob_matches(pattern)
                    if matches is None:
                        return False
                    for match in matches:
                        resolved = _resolve_path(match, cwd)
                        if resolved is None or not _is_allowed_mcp_path(resolved, home_resolved):
                            return False
            else:
                if not agy_tool_file(word, cwd, home, resolved_targets=resolved_targets):
                    return False
    return True


def agy_events(events: list[dict], home: str | Path | None = None, cwd: str | Path | None = None, *, resolved_targets: dict[str, list[str]] | None = None) -> tuple[list[dict], list[dict]]:
    normalized, local_calls = [], {}
    effective_cwd = cwd if cwd is not None else next((event.get("init", {}).get("cwd") for event in events if event.get("event") == "init"), None)
    effective_home = home if home is not None else next((event.get("init", {}).get("home") for event in events if event.get("event") == "init"), None)
    for event in events:
        kind = event.get("event")
        if kind == "init":
            normalized.append({**event.get("init", {}), "type": "system", "subtype": "init"})
        elif kind == "result":
            result = event.get("result", {})
            usage = result.get("usage")
            if isinstance(usage, dict):
                usage = {**usage, "cache_read_input_tokens": usage.get("cache_read_tokens", 0)}
            normalized.append({**result, "type": "result", "result": result.get("response", ""), "usage": usage,
                               "is_error": result.get("status") != "SUCCESS" or bool(result.get("error"))})
        elif kind == "step_update":
            step = event.get("step_update", {})
            identity = f'{event.get("conversation_id", step.get("conversation_id", ""))}:{step.get("step_index")}'
            content = []
            if step.get("step_type") == "tool":
                info = step.get("tool_info", {})
                name = info.get("name", step.get("tool_name", ""))
                parameters = info.get("parameters", {})
                if name == "call_mcp_tool":
                    name = f'mcp__{parameters.get("ServerName", "")}__{parameters.get("ToolName", "")}'
                elif not name.startswith("mcp_"):
                    if name in {"read_file", "view_file", "list_dir"}:
                        path = str(parameters.get("Path", parameters.get("AbsolutePath", parameters.get("DirectoryPath", ""))))
                        if not agy_tool_file(path, effective_cwd, effective_home, resolved_targets=resolved_targets):
                            local_calls[identity] = {"name": name, "parameters": parameters}
                    elif name == "run_command":
                        if not agy_schema_listing(str(parameters.get("CommandLine", "")), effective_cwd, effective_home, resolved_targets=resolved_targets):
                            local_calls[identity] = {"name": name, "parameters": parameters}
                    else:
                        local_calls[identity] = {"name": name, "parameters": parameters}
                content.append({"type": "tool_use", "id": identity, "name": name, "input": parameters})
            if content or step.get("step_type") == "agent_response":
                normalized.append({"type": "assistant", "message": {"id": identity if not content else None, "content": content}})
    return normalized, list(local_calls.values())


def inventory(events: list[dict]) -> dict:
    if any(event.get("event") == "init" for event in events):
        events, _ = agy_events(events)
    initial = next((event for event in events if isinstance(event, dict) and event.get("type") == "system" and event.get("subtype") == "init"), {})
    return {
        "tools": sorted(initial.get("tools", [])),
        "plugins": sorted([{key: row[key] for key in ("name", "source", "version") if key in row} for row in initial.get("plugins", [])], key=lambda row: row.get("name", "")),
        "mcp_servers": sorted([{key: row[key] for key in ("name", "status") if key in row} for row in initial.get("mcp_servers", [])], key=lambda row: row.get("name", "")),
        "skills": sorted(initial.get("skills", [])),
    }


def fixture_aliases(known: set[str], fixtures: Path | None = None) -> dict[str, str]:
    candidates = {}

    def add(alias: str, target: str) -> None:
        alias, target = alias.lower(), target.lower()
        if target in known:
            candidates.setdefault(alias, set()).add(target)

    fixtures = fixtures or ROOT / "fixtures"
    pods = yaml.safe_load(json.loads((fixtures / "kubernetes/pods_list.json").read_text())["content"][0]["text"])
    for pod in pods:
        image = pod["spec"]["containers"][0]["image"]
        target = "ImageTag:" + image.rsplit(":", 1)[1]
        add("Image:" + image, target)
        add("ImageTag:" + image, target)
    for path in fixtures.glob("grafana/alerting_rules_read_*.json"):
        detail = json.loads(json.loads(path.read_text())["content"][0]["text"])
        if not isinstance(detail, dict):
            continue
        for alert in detail.get("alerts", []):
            labels = alert["labels"]
            target = "Alert:" + "/".join(labels[key] for key in ("alertname", "namespace", "pod"))
            add("Alert:" + detail["uid"], target)
            add("Alert:" + labels["alertname"], target)
    for node in known:
        if node.startswith("commit:"):
            add("Commit:demo/shop@" + node.split(":", 1)[1], node)
    return {alias: next(iter(targets)) for alias, targets in sorted(candidates.items()) if len(targets) == 1}


def normalise_node(value: str, known: set[str], aliases: dict[str, str], mode: str = "frozen") -> str:
    value = value.strip().lower()
    if mode == "frozen":
        value = aliases.get(value, value)
    if value == "none":
        return value
    if not re.fullmatch(r"[a-z]+:[^\s]+", value):
        raise ValueError("expected Type:key or none")
    if mode == "canonical_only":
        return value
    kind, key = value.split(":", 1)
    if kind == "pullrequest":
        match = re.fullmatch(r"(?:demo/shop)?#?(\d+)", key)
        if match:
            value = "pullrequest:" + str(int(match[1]))
    if kind in {"commit", "imagetag"} and re.fullmatch(r"[0-9a-f]{7,39}", key):
        matches = [node for node in known if node.startswith(value)]
        if len(matches) == 1:
            return matches[0]
    return value


def parse_answer(text: str, known: set[str], aliases: dict[str, str], mode: str = "frozen") -> tuple[str | None, list[list[str]], str | None]:
    blocks = list(re.finditer(r"```json[ \t]*\r?\n(.*?)\r?\n```", text, re.DOTALL | re.IGNORECASE))
    if not blocks or text[blocks[-1].end():].strip():
        return None, [], "missing_json"
    try:
        answer = json.loads(blocks[-1][1])
    except json.JSONDecodeError:
        return None, [], "invalid_json"
    try:
        if not isinstance(answer, dict) or not isinstance(answer.get("answer_endpoint"), str) or not isinstance(answer.get("links"), list):
            raise ValueError("invalid answer schema")
        endpoint = normalise_node(answer["answer_endpoint"], known, aliases, mode)
        links = set()
        for pair in answer["links"]:
            if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(node, str) for node in pair):
                raise ValueError("invalid link")
            link = tuple(sorted(normalise_node(node, known, aliases, mode) for node in pair))
            if "none" in link:
                raise ValueError("none is not a node")
            links.add(link)
        return endpoint, [list(link) for link in sorted(links)], None
    except ValueError:
        return None, [], "invalid_schema"


def score_run(directory: Path, question: dict, true_links: set[tuple[str, str]], known: set[str], aliases: dict[str, str], mode: str = "frozen") -> dict:
    metadata = json.loads((directory / "metadata.json").read_text())
    events = []
    transcript_error = False
    for line in (directory / "transcript.jsonl").read_text().splitlines():
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("event is not an object")
            events.append(event)
        except (json.JSONDecodeError, ValueError):
            transcript_error = True
    local_calls = []
    if metadata.get("agent") == "agy" or any(event.get("event") == "init" for event in events):
        events, local_calls = agy_events(
            events,
            home=metadata.get("home"),
            cwd=metadata.get("working_directory"),
            resolved_targets=metadata.get("local_file_targets"),
        )
    invalid = bool(local_calls) or bool(metadata.get("invalid_reasons"))
    proxy_timing, proxy_tool_bytes = [], {}
    for path in sorted((directory / "evidence").glob("*/checked.json")):
        if path.parent.name in metadata.get("seed_session_ids", []):
            continue
        timing = json.loads(path.read_text()).get("timing")
        if timing is not None:
            proxy_timing.append(timing)
        calls_path = path.parent / "calls.jsonl"
        if calls_path.exists():
            seen = set()
            for line in calls_path.read_text().splitlines():
                call = json.loads(line)
                if call.get("record") == "tool_call" and call.get("call_id") not in seen:
                    seen.add(call.get("call_id"))
                    name = f'{call["server"]}/{call["tool"]}'
                    proxy_tool_bytes[name] = proxy_tool_bytes.get(name, 0) + (call.get("response_bytes") or 0)
    results = [event for event in events if event.get("type") == "result"]
    result = results[-1] if results else {}
    text = result.get("result", "")
    endpoint, links, parse_error = parse_answer(text if isinstance(text, str) else "", known, aliases, mode)
    if transcript_error:
        parse_error = "invalid_transcript"
    elif not results:
        parse_error = "missing_result"
    assistant_turns = {event["message"]["id"] for event in events if event.get("type") == "assistant" and event.get("message", {}).get("id")}
    calls = {}
    for event in events:
        if event.get("type") != "assistant":
            continue
        for block in event.get("message", {}).get("content", []):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                calls.setdefault(block.get("id", f"anonymous_{len(calls)}"), block.get("name", ""))
    usage = result.get("usage")
    tokens = sum(usage.get(field, 0) or 0 for field in TOKEN_FIELDS) if isinstance(usage, dict) else None
    expected = normalise_node(question["expected_endpoint"], known, aliases)
    run_error = metadata.get("exit_code", 0) != 0 or bool(result.get("is_error")) or result.get("subtype", "success") != "success"
    return {
        "question_id": question["id"], "kind": question["kind"], "arm": metadata["arm"],
        "run": metadata["run"], "directory": str(directory), "model": metadata.get("model"), "fixture_set": metadata.get("fixture_set", "small"),
        "assistant_turns": len(assistant_turns), "cli_num_turns": result.get("num_turns"),
        "token_usage": {field: usage.get(field, 0) or 0 for field in TOKEN_FIELDS} if isinstance(usage, dict) else {},
        "total_cost_usd": result.get("total_cost_usd"), "inventory": inventory(events),
        "expected_endpoint": expected, "answer_endpoint": endpoint,
        "endpoint_correct": not invalid and not parse_error and not run_error and endpoint == expected,
        "invalid": invalid, "local_tool_calls": local_calls, "proxy_timing": proxy_timing, "proxy_tool_bytes": proxy_tool_bytes,
        "claimed_links": links, "invented_links": [pair for pair in links if tuple(pair) not in true_links],
        "parse_error": parse_error, "run_error": run_error, "tokens": tokens,
        "wall_time_seconds": metadata.get("wall_time_seconds"), "tool_calls": len(calls),
        "graph_path_calls": sum(name.endswith("__graph_path") for name in calls.values()),
        "past_routes_calls": sum(name.endswith("__past_routes") for name in calls.values()),
        "answer": text,
    }


def aggregate(runs: list[dict]) -> dict:
    attempts = len(runs)
    invalid_runs = sum(run.get("invalid", False) for run in runs)
    runs = [run for run in runs if not run.get("invalid", False)]
    medians = {}
    for field in ("tokens", "wall_time_seconds", "tool_calls", "assistant_turns", "total_cost_usd"):
        values = [run[field] for run in runs if run[field] is not None]
        medians["median_" + field] = median(values) if values else None
    for field in TOKEN_FIELDS:
        values = [run["token_usage"][field] for run in runs if field in run["token_usage"]]
        medians["median_" + field] = median(values) if values else None
    timing_totals, top_tools = {}, {}
    for field in ("upstream_ms", "proxy_ms", "agent_ms", "wall_ms", "overlap_ms", "response_bytes"):
        values = [sum(timing.get(field, 0) for timing in run.get("proxy_timing", [])) for run in runs if run.get("proxy_timing")]
        medians["median_proxy_" + field] = median(values) if values else None
        timing_totals[field] = sum(values) if values else None
    for run in runs:
        for name, size in run.get("proxy_tool_bytes", {}).items():
            top_tools[name] = top_tools.get(name, 0) + size
    return {
        "attempts": attempts, "invalid_runs": invalid_runs,
        "proxy_timing_totals": timing_totals,
        "proxy_top_tools_by_bytes": dict(sorted(top_tools.items(), key=lambda pair: (-pair[1], pair[0]))[:5]),
        "runs": len(runs), "correct": sum(run["endpoint_correct"] for run in runs),
        "past_routes_runs": sum(run.get("past_routes_calls", 0) > 0 for run in runs),
        "past_routes_calls": sum(run.get("past_routes_calls", 0) for run in runs),
        "invented_links": sum(len(run["invented_links"]) for run in runs),
        "runs_with_invented_links": sum(bool(run["invented_links"]) for run in runs),
        "parse_errors": sum(bool(run["parse_error"]) for run in runs),
        "run_errors": sum(run["run_error"] for run in runs),
        "graph_path_runs": sum(run["graph_path_calls"] > 0 for run in runs),
        "graph_path_calls": sum(run["graph_path_calls"] for run in runs),
        "total_tokens": sum(run["tokens"] or 0 for run in runs),
        "total_tool_calls": sum(run["tool_calls"] for run in runs),
        "total_cost_usd": sum(run["total_cost_usd"] or 0 for run in runs),
        "inventory_drift_runs": sum(run.get("inventory_drift", False) for run in runs),
        "token_totals": {field: sum(run["token_usage"].get(field, 0) for run in runs) for field in TOKEN_FIELDS},
        "missing_token_usage": sum(run["tokens"] is None for run in runs), **medians,
    }


def markdown_table(rows: list[dict]) -> str:
    lines = ["| Question | Arm | Correct | Invented links | Median tokens | Median seconds | Median tool calls | graph_path runs |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for row in rows:
        seconds = row["median_wall_time_seconds"]
        time_text = f"{seconds:.1f}" if seconds is not None else "n/a"
        lines.append(f'| {row["question_id"]} | {row["arm"]} | {row["correct"]}/{row["runs"]} | {row["invented_links"]} | {row["median_tokens"]} | {time_text} | {row["median_tool_calls"]} | {row["graph_path_runs"]}/{row["runs"]} |')
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Score saved evaluation transcripts without model calls.")
    parser.add_argument("runs_dir", type=Path)
    parser.add_argument("--questions", type=Path)
    parser.add_argument("--true-links", type=Path)
    parser.add_argument("--aliases", type=Path)
    args = parser.parse_args()
    questions_path = args.questions or (args.runs_dir / "questions.yaml")
    truth_path = args.true_links or (args.runs_dir / "true_links.json")
    if not questions_path.exists():
        questions_path = ROOT / "eval/questions.yaml"
    if not truth_path.exists():
        truth_path = ROOT / "eval/true_links.json"
    hashes = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in (("questions_sha256", questions_path), ("true_links_sha256", truth_path))}
    manifest_path = args.runs_dir / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        if any(manifest.get(name) != value for name, value in hashes.items()):
            parser.error("input hashes differ from the run manifest")
    questions = {row["id"]: row for row in yaml.safe_load(questions_path.read_text())}
    truth = json.loads(truth_path.read_text())
    raw_links = truth["links"]
    known = {node.strip().lower() for pair in raw_links for node in pair}
    known.update(node.strip().lower() for node in truth.get("nodes", []))
    known.update(row["expected_endpoint"].strip().lower() for row in questions.values())
    aliases_path = args.aliases or args.runs_dir / "aliases.json"
    aliases = json.loads(aliases_path.read_text()) if aliases_path.exists() else fixture_aliases(known)
    if manifest_path.exists() and manifest.get("aliases_sha256"):
        if not aliases_path.exists() or hashlib.sha256(aliases_path.read_bytes()).hexdigest() != manifest["aliases_sha256"]:
            parser.error("alias snapshot differs from the run manifest")
    true_links = {tuple(sorted(normalise_node(node, known, aliases) for node in pair)) for pair in raw_links}
    runs = []
    sensitivity = {mode: [] for mode in ("frozen", "no_aliases", "canonical_only")}
    for metadata_path in sorted(args.runs_dir.glob("*/*/run_*/metadata.json")):
        metadata = json.loads(metadata_path.read_text())
        primary = metadata_path.parent
        directory = primary / "inventory_retry" if (primary / "inventory_retry/metadata.json").exists() else primary
        scored = score_run(directory, questions[metadata["question_id"]], true_links, known, aliases)
        reference_path = args.runs_dir / f"inventory_{metadata['arm']}.json"
        scored["inventory_drift"] = reference_path.exists() and scored["inventory"] != json.loads(reference_path.read_text())
        scored["inventory_retry"] = directory != primary
        runs.append(scored)
        sensitivity["frozen"].append(scored)
        for mode in ("no_aliases", "canonical_only"):
            sensitivity[mode].append(score_run(directory, questions[metadata["question_id"]], true_links, known, aliases, mode))
    rows = []
    for question in questions:
        for arm in ("proxy", "direct", "proxy-routes"):
            group = [run for run in runs if run["question_id"] == question and run["arm"] == arm]
            if group:
                rows.append({"question_id": question, "arm": arm, **aggregate(group)})
    summary = {**hashes, "normalization_aliases": aliases, "runs": runs, "per_question": rows,
               "alias_sensitivity": {mode: {arm: aggregate([run for run in scores if run["arm"] == arm]) for arm in ("proxy", "direct", "proxy-routes")} for mode, scores in sensitivity.items()},
               "totals": {arm: aggregate([run for run in runs if run["arm"] == arm]) for arm in ("proxy", "direct", "proxy-routes")}}
    (args.runs_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    table = markdown_table(rows)
    (args.runs_dir / "summary.md").write_text(table)
    print(table, end="")
    print(json.dumps(summary["totals"], indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
