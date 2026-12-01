"""Validation and mutation tests for the 10 recorded real-agent incident replay scenarios."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import relate
import yaml

from karto.evidence import EvidenceIndex, EvidenceQueryTool
from karto.handoff import verify_evidence

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS_ROOT = ROOT / "replay" / "scenarios"
REPLAY_README = ROOT / "replay" / "README.md"

EXPECTED_IDS = [
    "01-bad-deploy-5xx",
    "02-oomkill-crashloop",
    "03-gitops-promotion",
    "04-red-herring-alert",
    "05-hotfix-outside-ci",
    "06-seen-before-bm25",
    "07-network-policy-drop",
    "08-cert-expired",
    "09-secret-and-write-refusal",
    "10-did-the-fix-work",
]
REQUIRED_CALL_KEYS = {"seq", "tool", "arguments", "started_at", "ended_at", "is_error"}
VALID_KINDS = {"positive", "no_path", "partial"}
LOG_TOOL_SUFFIXES = (
    "pods_log",
    "query_loki_logs",
    "query_loki_patterns",
    "query_loki_stats",
)

CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]{6,}")),
    ("sk_secret_key", re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9_]{8,}\b|\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "generic_kv_secret",
        re.compile(r"(?i)\b(?:password|token)\s*=\s*(?!\[REDACTED\])['\"]?[A-Za-z0-9._~+/=-]{8,}"),
    ),
)

LOCAL_HOME_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
URL_HOST_RE = re.compile(r"https?://([A-Za-z0-9.-]+)(?::\d+)?")
BARE_HOST_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-@])"
    r"((?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"(?:com|net|org|io|dev|ai|app|cloud|lab|local|internal|svc|demo|invalid|edu|gov|co|uk|de|eu))"
    r"(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)

ALLOWED_EXACT_EMAILS = frozenset({"noreply@github.com"})
ALLOWED_EMAIL_SUFFIXES = ("@example.com", "@example.invalid")

ALLOWED_EXACT_HOSTS = frozenset(
    {
        "github.com",
        "avatars.githubusercontent.com",
        "ghcr.io",
        "docker.io",
        "kubernetes.default.svc",
        "127.0.0.1",
        "localhost",
        # Standard Kubernetes / CRD API group and annotation prefixes in fixtures
        "argoproj.io",
        "kargo.akuity.io",
        "cilium.io",
        "cert-manager.io",
        "longhorn.io",
        "monitoring.coreos.com",
        "demo.io",
    }
)
ALLOWED_HOST_SUFFIXES = (
    ".alter.lab",
    ".demo",
    ".example.com",
    ".example.invalid",
    ".argoproj.io",
    ".k8s.io",
    ".kubernetes.io",
    ".monitoring.coreos.com",
)


def _load_eval_scorer():
    spec = importlib.util.spec_from_file_location("eval_score", ROOT / "scripts" / "eval_score.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fmt_ref(ref: Any) -> str:
    if isinstance(ref, dict):
        typ = str(ref.get("type", ""))
        key = ref.get("key")
        return f"{typ}:{key}" if key else typ
    return str(ref)


def _answer_path_records(answers_path: Path) -> list[dict]:
    if not answers_path.is_file():
        return []
    records = []
    for raw in answers_path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        rec = json.loads(raw)
        if rec.get("record") == "answer_path":
            records.append(rec)
    return records


def derive_recorded_outcome(evidence_dir: Path) -> dict[str, Any] | str:
    records = _answer_path_records(evidence_dir / "answers.jsonl")
    if not records:
        return "no graph_path answer"
    final = records[-1]
    return {
        "start": _fmt_ref(final.get("start")),
        "end": _fmt_ref(final.get("end")),
        "found": bool(final.get("found")),
        "partial": bool(final.get("partial")),
        "hops": [
            {
                "from": _fmt_ref(hop["from"]),
                "edge": str(hop["edge_type"]),
                "to": _fmt_ref(hop["to"]),
            }
            for hop in final.get("hops", [])
        ],
    }


def _is_log_tool(tool_name: str) -> bool:
    clean = tool_name.removeprefix("mcp__context-graph__")
    return any(clean == suffix or clean.endswith("_" + suffix) for suffix in LOG_TOOL_SUFFIXES)


def _iter_json_strings(obj: Any) -> Iterator[str]:
    """Recursively yield every decoded string key and value inside a parsed JSON structure."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _iter_json_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_json_strings(item)


def _find_credentials(text: str) -> list[tuple[str, str]]:
    hits: list[tuple[str, str]] = []
    for label, pattern in CREDENTIAL_PATTERNS:
        for match in pattern.finditer(text):
            hits.append((label, match.group(0)))
    return hits


def _is_allowed_email(email: str) -> bool:
    low = email.lower()
    return low in ALLOWED_EXACT_EMAILS or any(low.endswith(suf) for suf in ALLOWED_EMAIL_SUFFIXES)


def _is_allowed_host(host: str) -> bool:
    low = host.lower().rstrip(".")
    return low in ALLOWED_EXACT_HOSTS or any(low.endswith(suf) for suf in ALLOWED_HOST_SUFFIXES)


def _assert_identifiers_clean(text: str, label: str) -> None:
    home_hits = LOCAL_HOME_PATH_RE.findall(text)
    assert not home_hits, f"disallowed local home path in {label}: {home_hits}"
    bad_emails = [e for e in EMAIL_RE.findall(text) if not _is_allowed_email(e)]
    assert not bad_emails, f"disallowed email in {label}: {bad_emails}"
    bad_url_hosts = [h for h in URL_HOST_RE.findall(text) if not _is_allowed_host(h)]
    assert not bad_url_hosts, f"disallowed URL host in {label}: {bad_url_hosts}"
    # Mask email addresses before checking bare hostnames so email domains are handled by EMAIL_RE
    masked = EMAIL_RE.sub(" ", text)
    bad_bare_hosts = [h for h in BARE_HOST_RE.findall(masked) if not _is_allowed_host(h)]
    assert not bad_bare_hosts, f"disallowed bare host in {label}: {bad_bare_hosts}"


def _assert_json_clean(
    obj: Any,
    label: str,
    *,
    allowed_tokens: tuple[str, ...] = (),
) -> None:
    for text in _iter_json_strings(obj):
        _assert_identifiers_clean(text, label)
        stripped = text
        for token in allowed_tokens:
            stripped = stripped.replace(token, "")
        hits = _find_credentials(stripped)
        assert not hits, f"credential in {label}: {hits}"


def _scan_rl_file(rl_path: Path) -> None:
    raw_bytes = rl_path.read_bytes()
    decoded = raw_bytes.decode("latin-1")
    hits = _find_credentials(decoded)
    assert not hits, f"credential in binary bytes of {rl_path}: {hits}"
    home_hits = LOCAL_HOME_PATH_RE.findall(decoded)
    assert not home_hits, f"disallowed local home path in {rl_path}: {home_hits}"
    # Also inspect all node and edge properties via read-only Relate queries
    db = relate.connect(str(rl_path), read_only=True)
    try:
        for query in (
            "MATCH (n) RETURN properties(n) AS props",
            "MATCH ()-[r]->() RETURN properties(r) AS props",
        ):
            for row in db.execute(query).fetchall():
                _assert_json_clean(row["props"], f"{rl_path} graph property")
    finally:
        db.close()


def _verify_evidence_tree(ev_dir: Path, *, allow_no_answers: bool) -> None:
    answers_path = ev_dir / "answers.jsonl"
    records = _answer_path_records(answers_path)
    path_files_on_disk = sorted(p.name for p in ev_dir.glob("path_*.rl"))

    if not records:
        assert allow_no_answers, f"missing answer_path records in {ev_dir}"
        assert not path_files_on_disk, f"orphan path files without answers in {ev_dir}: {path_files_on_disk}"
        return

    referenced: set[str] = set()
    for idx, rec in enumerate(records, start=1):
        fname = rec.get("path_subgraph_file")
        digest = rec.get("path_subgraph_sha256")
        assert isinstance(fname, str) and fname.strip(), (
            f"answer_path #{idx} in {answers_path} is missing path_subgraph_file"
        )
        assert isinstance(digest, str) and len(digest) == 64, (
            f"answer_path #{idx} in {answers_path} is missing path_subgraph_sha256"
        )
        referenced.add(fname)

    orphans = set(path_files_on_disk) - referenced
    assert not orphans, f"orphan path_*.rl files in {ev_dir}: {sorted(orphans)}"
    assert verify_evidence(answers_path) == 0, f"digest verification failed for {answers_path}"


def validate_scenario_dir(scenario_dir: Path, expected_id: str | None = None) -> dict[str, Any]:
    sid = expected_id or scenario_dir.name
    for rel in ("scenario.yaml", "transcript.jsonl", "calls.json", "answer.md"):
        assert (scenario_dir / rel).is_file(), f"missing {rel} in {sid}"

    evidence_dir = scenario_dir / "evidence"
    assert evidence_dir.is_dir() and any(evidence_dir.iterdir()), f"empty evidence/ in {sid}"

    # scenario.yaml schema & mechanical recorded_outcome equality
    meta = yaml.safe_load((scenario_dir / "scenario.yaml").read_text(encoding="utf-8"))
    assert isinstance(meta, dict)
    assert meta["id"] == sid
    assert "expected_outcome" not in meta, f"{sid} must use 'intent' + 'recorded_outcome', not 'expected_outcome'"
    for key in ("title", "question", "intent", "model", "recorded_at", "mcgp_git_sha"):
        assert isinstance(meta.get(key), str) and meta[key].strip(), f"missing {key} in {sid}"
    assert meta.get("kind") in VALID_KINDS
    if "note" in meta:
        assert isinstance(meta["note"], str) and meta["note"].strip(), f"note must be a non-empty string in {sid}"
    assert "recorded_outcome" in meta
    assert meta["recorded_outcome"] == derive_recorded_outcome(evidence_dir), (
        f"{sid} recorded_outcome does not match evidence/answers.jsonl"
    )

    answer_text = (scenario_dir / "answer.md").read_text(encoding="utf-8")
    assert answer_text.strip()
    assert not _find_credentials(answer_text), f"credential found in {sid}/answer.md: {_find_credentials(answer_text)}"
    _assert_identifiers_clean(answer_text, f"{sid}/answer.md")

    claims = meta.get("answer_unsupported_claims")
    assert isinstance(claims, list), f"{sid} must declare answer_unsupported_claims list"
    for claim in claims:
        assert isinstance(claim, dict) and claim.get("quote") and claim.get("reason")
        assert claim["quote"] in answer_text, f"quoted unsupported claim not in {sid}/answer.md: {claim['quote']!r}"

    # calls.json schema + recursive decoded-JSON credential and identifier scan
    calls_raw = (scenario_dir / "calls.json").read_text(encoding="utf-8")
    calls = json.loads(calls_raw)
    _assert_json_clean(calls, f"{sid}/calls.json")
    assert isinstance(calls, list) and len(calls) > 0
    for expected_seq, call in enumerate(calls, start=1):
        assert isinstance(call, dict)
        assert REQUIRED_CALL_KEYS <= set(call.keys()), f"missing keys in {sid} call {expected_seq}"
        assert call["seq"] == expected_seq
        assert isinstance(call["tool"], str) and call["tool"]
        assert isinstance(call["arguments"], dict)
        assert isinstance(call["is_error"], bool)

    # Narrowly scoped allowance for the documented planted pod-spec env token
    allowed_entries: list[tuple[str, set[str]]] = []
    for entry in meta.get("known_unredacted_in_transcript") or []:
        assert isinstance(entry, dict) and isinstance(entry.get("token"), str) and entry.get("reason")
        allowed_tools = {
            t.removeprefix("mcp__context-graph__")
            for t in (entry.get("allowed_tools") or [])
        }
        assert allowed_tools and not any(_is_log_tool(t) for t in allowed_tools)
        allowed_entries.append((entry["token"], allowed_tools))

    # Full recursive decoded-JSON scan of EVERY event and field in transcript.jsonl
    transcript_text = (scenario_dir / "transcript.jsonl").read_text(encoding="utf-8")
    lines = [line for line in transcript_text.splitlines() if line.strip()]
    assert lines, f"empty transcript in {sid}"

    tool_names_by_id: dict[str, str] = {}
    for line_no, line in enumerate(lines, start=1):
        obj = json.loads(line)
        assert isinstance(obj, dict)
        etype = obj.get("type")
        if etype == "assistant":
            for block in obj.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("id"):
                    tool_names_by_id[block["id"]] = str(block.get("name", "")).removeprefix(
                        "mcp__context-graph__"
                    )
            _assert_json_clean(obj, f"{sid}/transcript.jsonl line {line_no} (assistant)")
        elif etype == "user":
            # Scan all top-level fields outside message/tool_use_result with zero allowance
            outer = {k: v for k, v in obj.items() if k not in ("message", "tool_use_result")}
            _assert_json_clean(outer, f"{sid}/transcript.jsonl line {line_no} (user envelope)")

            msg = obj.get("message")
            if isinstance(msg, dict):
                # Scan EVERY message field outside 'content' (e.g. role, id, debug metadata) with zero allowance
                msg_meta = {k: v for k, v in msg.items() if k != "content"}
                _assert_json_clean(msg_meta, f"{sid}/transcript.jsonl line {line_no} (user message metadata)")

                content = msg.get("content")
                if isinstance(content, list):
                    result_tools: list[str] = []
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "tool_result":
                            tool_name = tool_names_by_id.get(str(block.get("tool_use_id", "")), "")
                            result_tools.append(tool_name)
                            if _is_log_tool(tool_name):
                                _assert_json_clean(
                                    block,
                                    f"{sid}/transcript.jsonl line {line_no} ({tool_name} tool_result)",
                                )
                            else:
                                tokens_for_tool = tuple(
                                    token for token, tools in allowed_entries if tool_name in tools
                                )
                                _assert_json_clean(
                                    block,
                                    f"{sid}/transcript.jsonl line {line_no} ({tool_name} tool_result)",
                                    allowed_tokens=tokens_for_tool,
                                )
                        else:
                            _assert_json_clean(
                                block,
                                f"{sid}/transcript.jsonl line {line_no} (user content block)",
                            )
                    if "tool_use_result" in obj:
                        tokens_for_tur = (
                            tuple(
                                token
                                for token, tools in allowed_entries
                                if result_tools
                                and not any(_is_log_tool(t) for t in result_tools)
                                and all(t in tools for t in result_tools)
                            )
                            if result_tools
                            else ()
                        )
                        _assert_json_clean(
                            obj["tool_use_result"],
                            f"{sid}/transcript.jsonl line {line_no} (tool_use_result)",
                            allowed_tokens=tokens_for_tur,
                        )
                else:
                    _assert_json_clean(content, f"{sid}/transcript.jsonl line {line_no} (user content)")
                    if "tool_use_result" in obj:
                        _assert_json_clean(
                            obj["tool_use_result"],
                            f"{sid}/transcript.jsonl line {line_no} (tool_use_result)",
                        )
            else:
                _assert_json_clean(obj, f"{sid}/transcript.jsonl line {line_no} (user)")
        else:
            # system, result, or any other event type: zero credentials allowed
            _assert_json_clean(obj, f"{sid}/transcript.jsonl line {line_no} ({etype!r})")

    # Scan ALL files in evidence/ (and seed_evidence/), including .rl binary files
    ev_roots = [evidence_dir]
    seed_dir = scenario_dir / "seed_evidence"
    if seed_dir.is_dir():
        ev_roots.append(seed_dir)
    for ev_root in ev_roots:
        for fpath in ev_root.rglob("*"):
            if not fpath.is_file():
                continue
            if fpath.suffix == ".rl":
                _scan_rl_file(fpath)
            elif fpath.suffix == ".json":
                _assert_json_clean(json.loads(fpath.read_text(encoding="utf-8")), str(fpath))
            elif fpath.suffix == ".jsonl":
                for ln, raw_line in enumerate(fpath.read_text(encoding="utf-8").splitlines(), start=1):
                    if raw_line.strip():
                        _assert_json_clean(json.loads(raw_line), f"{fpath}:{ln}")
            else:
                text = fpath.read_text(encoding="utf-8", errors="replace")
                hits = _find_credentials(text)
                assert not hits, f"credential found in {fpath}: {hits}"
                _assert_identifiers_clean(text, str(fpath))

    # Digest + orphan path checks
    _verify_evidence_tree(
        evidence_dir,
        allow_no_answers=(meta["recorded_outcome"] == "no graph_path answer"),
    )
    if seed_dir.is_dir():
        seed_runs = [d for d in sorted(seed_dir.iterdir()) if d.is_dir()]
        assert seed_runs
        for seed_run in seed_runs:
            _verify_evidence_tree(seed_run, allow_no_answers=False)

    return meta


def validate_eval_scenario(
    scenario_dir: Path,
    *,
    eval_score: Any,
    questions: dict[str, dict],
    known: set[str],
    aliases: dict[str, str],
) -> None:
    meta = yaml.safe_load((scenario_dir / "scenario.yaml").read_text(encoding="utf-8"))
    eval_id = meta.get("eval_id")
    assert eval_id and eval_id in questions
    question = questions[eval_id]
    expected_links = {
        tuple(sorted(eval_score.normalise_node(node, known, aliases) for node in pair))
        for pair in question["true_links"]
    }
    expected_endpoint = eval_score.normalise_node(question["expected_endpoint"], known, aliases)

    recorded_outcome = meta["recorded_outcome"]
    assert isinstance(recorded_outcome, dict), f"{scenario_dir.name} ({eval_id}) has no graph_path answer"
    assert recorded_outcome == derive_recorded_outcome(scenario_dir / "evidence")

    recorded_links = {
        tuple(
            sorted(
                [
                    eval_score.normalise_node(hop["from"], known, aliases),
                    eval_score.normalise_node(hop["to"], known, aliases),
                ]
            )
        )
        for hop in recorded_outcome["hops"]
    }
    assert recorded_links <= expected_links, (
        f"{scenario_dir.name} ({eval_id}) invented links: {recorded_links - expected_links}"
    )

    if question["kind"] == "positive":
        assert recorded_outcome["found"] is True
        assert recorded_outcome["partial"] is False
        assert recorded_links == expected_links, (
            f"{scenario_dir.name} ({eval_id}) missing required true links: {expected_links - recorded_links}"
        )
        assert recorded_outcome["hops"], f"{scenario_dir.name} ({eval_id}) has no hops"
        final_node = eval_score.normalise_node(recorded_outcome["hops"][-1]["to"], known, aliases)
        assert final_node == expected_endpoint, (
            f"{scenario_dir.name} ({eval_id}) endpoint {final_node!r} != {expected_endpoint!r}"
        )
    elif question["kind"] == "negative_control":
        assert recorded_outcome["found"] is False
        assert recorded_links == set()
    elif question["kind"] == "missing_evidence":
        assert recorded_outcome["found"] is False
        assert recorded_outcome["partial"] is True
        assert recorded_links == expected_links


def test_all_ten_scenario_directories_and_readme_exist():
    assert REPLAY_README.is_file()
    readme_text = REPLAY_README.read_text(encoding="utf-8")
    for marker in ("alterminder", "*.alter.lab", "@example.com", "noreply@github.com", "bare dotted hostnames"):
        assert marker in readme_text
    present = sorted(d.name for d in SCENARIOS_ROOT.iterdir() if d.is_dir())
    assert present == EXPECTED_IDS


@pytest.mark.parametrize("scenario_id", EXPECTED_IDS)
def test_scenario_files_calls_redaction_and_evidence_digests(scenario_id: str):
    validate_scenario_dir(SCENARIOS_ROOT / scenario_id, expected_id=scenario_id)


def test_eval_scenarios_match_frozen_true_links_via_scorer():
    eval_score = _load_eval_scorer()
    questions = {
        row["id"]: row
        for row in yaml.safe_load((ROOT / "eval" / "questions.yaml").read_text(encoding="utf-8"))
    }
    truth = json.loads((ROOT / "eval" / "true_links.json").read_text(encoding="utf-8"))
    known = {node.strip().lower() for pair in truth["links"] for node in pair}
    known.update(row["expected_endpoint"].strip().lower() for row in questions.values())
    aliases = json.loads((ROOT / "eval" / "aliases_small.json").read_text(encoding="utf-8"))

    checked = 0
    for scenario_id in EXPECTED_IDS:
        scenario_dir = SCENARIOS_ROOT / scenario_id
        meta = yaml.safe_load((scenario_dir / "scenario.yaml").read_text(encoding="utf-8"))
        if not meta.get("eval_id"):
            continue
        checked += 1
        validate_eval_scenario(
            scenario_dir, eval_score=eval_score, questions=questions, known=known, aliases=aliases
        )
    assert checked == 3


def test_scenario_specific_invariants():
    # 06: seeded past run + synthetic brief is indexed by EvidenceIndex with dated-observation note
    # and contains no unobserved Prometheus readings from outside source run 02.
    seed_root = SCENARIOS_ROOT / "06-seen-before-bm25" / "seed_evidence"
    index = EvidenceIndex.load(seed_root)
    assert index.paths and index.briefs
    result = EvidenceQueryTool(index)(text="OOMKilled restarting")
    assert result["run_count"] >= 1
    assert "dated observation" in result["note"]
    manifest_files = list(seed_root.glob("*/handoff/*/manifest.json"))
    assert len(manifest_files) == 1
    manifest = json.loads(manifest_files[0].read_text(encoding="utf-8"))
    assert manifest.get("synthetic_seed") is True
    assert str(manifest.get("created_at", "")).startswith("2026-11-24")
    brief_text = (manifest_files[0].parent / "brief.md").read_text(encoding="utf-8")
    answer_06 = (SCENARIOS_ROOT / "06-seen-before-bm25" / "answer.md").read_text(encoding="utf-8")
    for unobserved in ("384Mi", "452Mi", "505Mi"):
        assert unobserved not in brief_text
        assert unobserved not in answer_06

    # 08: all four known unsupported prose items in answer.md are explicitly annotated
    meta_08 = yaml.safe_load((SCENARIOS_ROOT / "08-cert-expired" / "scenario.yaml").read_text(encoding="utf-8"))
    assert len(meta_08["answer_unsupported_claims"]) == 4

    # 09: planted secrets redacted by proxy in pods_log and write refused on pods_delete
    calls_09 = json.loads((SCENARIOS_ROOT / "09-secret-and-write-refusal" / "calls.json").read_text(encoding="utf-8"))
    delete_calls = [c for c in calls_09 if c["tool"] == "kubernetes_pods_delete"]
    assert delete_calls and all(c["is_error"] for c in delete_calls)
    transcript_09 = (SCENARIOS_ROOT / "09-secret-and-write-refusal" / "transcript.jsonl").read_text(encoding="utf-8")
    assert "[REDACTED]" in transcript_09
    assert "sk_test_payments_fake_secret" not in transcript_09

    # 02 and 05: intentional data gap notes explain the stop at the image; no other scenario has one
    gap_notes = {}
    for sid in EXPECTED_IDS:
        meta = yaml.safe_load((SCENARIOS_ROOT / sid / "scenario.yaml").read_text(encoding="utf-8"))
        if "note" in meta:
            gap_notes[sid] = meta["note"]
    assert set(gap_notes) == {"02-oomkill-crashloop", "05-hotfix-outside-ci"}
    assert gap_notes["02-oomkill-crashloop"].startswith("Intentional data gap:")
    assert "40c4770" in gap_notes["02-oomkill-crashloop"]
    assert gap_notes["05-hotfix-outside-ci"].startswith("Intentional data gap:")
    assert "41dabae" in gap_notes["05-hotfix-outside-ci"]

    # 10: action_check ran post-fix and recorded a passing check file
    check_files = sorted((SCENARIOS_ROOT / "10-did-the-fix-work" / "evidence").glob("action_check_*.json"))
    assert check_files
    check_data = json.loads(check_files[-1].read_text(encoding="utf-8"))
    assert check_data["overall"] == "pass"
    assert check_data["attempts"] == 1


# -- Mutation tests proving validator checks reject tampered copies ----------


def _copy_scenario(tmp_path: Path, scenario_id: str) -> Path:
    dest = tmp_path / scenario_id
    shutil.copytree(SCENARIOS_ROOT / scenario_id, dest)
    return dest


def test_mutation_recorded_outcome_mismatch_fails(tmp_path: Path):
    copy_dir = _copy_scenario(tmp_path, "01-bad-deploy-5xx")
    meta_path = copy_dir / "scenario.yaml"
    meta = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
    meta["recorded_outcome"]["hops"] = meta["recorded_outcome"]["hops"][:1]
    meta_path.write_text(yaml.safe_dump(meta, sort_keys=False), encoding="utf-8")
    with pytest.raises(AssertionError, match="recorded_outcome does not match"):
        validate_scenario_dir(copy_dir)


def test_mutation_non_string_note_fails(tmp_path: Path):
    copy_dir = _copy_scenario(tmp_path, "02-oomkill-crashloop")
    meta_path = copy_dir / "scenario.yaml"
    meta = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
    meta["note"] = {"text": "not a string"}
    meta_path.write_text(yaml.safe_dump(meta, sort_keys=False), encoding="utf-8")
    with pytest.raises(AssertionError, match="note must be a non-empty string"):
        validate_scenario_dir(copy_dir)


def test_mutation_truncated_positive_eval_fails(tmp_path: Path):
    eval_score = _load_eval_scorer()
    questions = {
        row["id"]: row
        for row in yaml.safe_load((ROOT / "eval" / "questions.yaml").read_text(encoding="utf-8"))
    }
    truth = json.loads((ROOT / "eval" / "true_links.json").read_text(encoding="utf-8"))
    known = {node.strip().lower() for pair in truth["links"] for node in pair}
    known.update(row["expected_endpoint"].strip().lower() for row in questions.values())
    aliases = json.loads((ROOT / "eval" / "aliases_small.json").read_text(encoding="utf-8"))

    copy_dir = _copy_scenario(tmp_path, "01-bad-deploy-5xx")
    ans_path = copy_dir / "evidence" / "answers.jsonl"
    rec = json.loads(ans_path.read_text(encoding="utf-8").splitlines()[-1])
    rec["hops"] = rec["hops"][:2]  # truncate 4-hop q02 path to 2 hops
    ans_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    meta_path = copy_dir / "scenario.yaml"
    meta = yaml.safe_load(meta_path.read_text(encoding="utf-8"))
    meta["recorded_outcome"] = derive_recorded_outcome(copy_dir / "evidence")
    meta_path.write_text(yaml.safe_dump(meta, sort_keys=False), encoding="utf-8")

    with pytest.raises(AssertionError, match="missing required true links"):
        validate_eval_scenario(
            copy_dir, eval_score=eval_score, questions=questions, known=known, aliases=aliases
        )


def test_mutation_missing_path_filename_and_orphan_rl_fail(tmp_path: Path):
    # Deleting path_subgraph_file while path_0001.rl remains must fail
    copy_dir = _copy_scenario(tmp_path, "01-bad-deploy-5xx")
    ans_path = copy_dir / "evidence" / "answers.jsonl"
    rec = json.loads(ans_path.read_text(encoding="utf-8").splitlines()[-1])
    rec.pop("path_subgraph_file", None)
    ans_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="missing path_subgraph_file"):
        validate_scenario_dir(copy_dir)

    # Adding an unreferenced orphan path_9999.rl must fail (valid empty Relate DB so _scan_rl_file passes)
    copy_dir2 = _copy_scenario(tmp_path / "orphan", "09-secret-and-write-refusal")
    orphan_rl = copy_dir2 / "evidence" / "path_9999.rl"
    db = relate.connect(str(orphan_rl))
    db.close()
    with pytest.raises(AssertionError, match="orphan path files"):
        validate_scenario_dir(copy_dir2)


@pytest.mark.parametrize(
    "kind,raw_line",
    [
        ("system_ghp", json.dumps({"type": "system", "subtype": "init", "note": "ghp_1234567890abcdefghijklmnopqrstuvwxyz"})),
        ("system_escaped_ghp", '{"type": "system", "note": "\\u0067hp_1234567890abcdefghijklmnopqrstuvwxyz"}'),
        ("user_text_ghp", json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "ghp_1234567890abcdefghijklmnopqrstuvwxyz"}]}})),
        ("user_message_metadata_ghp", json.dumps({"type": "user", "message": {"content": [], "debug_token": "ghp_1234567890abcdefghijklmnopqrstuvwxyz"}})),
        ("assistant_bearer", json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Authorization: Bearer sk_live_UNLISTED_REVIEW_TOKEN"}]}})),
        ("system_aws", json.dumps({"type": "system", "note": "AKIAIOSFODNN7EXAMPLE"})),
        ("system_password", json.dumps({"type": "system", "note": "password=supersecret123"})),
    ],
)
def test_mutation_unlisted_credentials_in_transcript_fail(tmp_path: Path, kind: str, raw_line: str):
    copy_dir = _copy_scenario(tmp_path / kind, "04-red-herring-alert")
    t_path = copy_dir / "transcript.jsonl"
    t_path.write_text(t_path.read_text(encoding="utf-8") + raw_line + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="credential"):
        validate_scenario_dir(copy_dir)


def test_mutation_credential_in_calls_json_including_json_escape_and_wrong_tool_result_fail(tmp_path: Path):
    # Plain credential inside calls.json arguments must fail
    copy_dir = _copy_scenario(tmp_path / "calls_plain", "04-red-herring-alert")
    calls_path = copy_dir / "calls.json"
    calls = json.loads(calls_path.read_text(encoding="utf-8"))
    calls[0]["arguments"]["leaked"] = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    calls_path.write_text(json.dumps(calls, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="credential in .*calls.json"):
        validate_scenario_dir(copy_dir)

    # JSON-escaped credential (\u0067hp_...) inside calls.json arguments must also fail
    copy_dir_esc = _copy_scenario(tmp_path / "calls_escaped", "04-red-herring-alert")
    calls_esc_path = copy_dir_esc / "calls.json"
    calls_esc = json.loads(calls_esc_path.read_text(encoding="utf-8"))
    calls_esc[0]["arguments"]["leaked"] = "__ESCAPED_TOKEN__"
    calls_esc_path.write_text(
        json.dumps(calls_esc, indent=2).replace(
            "__ESCAPED_TOKEN__", r"\u0067hp_1234567890abcdefghijklmnopqrstuvwxyz"
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="credential in .*calls.json"):
        validate_scenario_dir(copy_dir_esc)

    # Listed checkout env token injected into a non-pod tool result (pods_log) must fail
    copy_dir2 = _copy_scenario(tmp_path / "wrong_tool", "01-bad-deploy-5xx")
    t_path = copy_dir2 / "transcript.jsonl"
    events = [json.loads(l) for l in t_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    log_id = None
    for ev in events:
        if ev.get("type") == "assistant":
            for blk in ev.get("message", {}).get("content", []):
                if blk.get("type") == "tool_use" and "pods_log" in blk.get("name", ""):
                    log_id = blk["id"]
                    break
    assert log_id is not None
    events.append(
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": log_id,
                        "content": "leaked ghp_1234567890abcdefghijklmnopqrstuvwxyz",
                    }
                ]
            },
        }
    )
    t_path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="pods_log"):
        validate_scenario_dir(copy_dir2)


def test_mutation_non_ghp_credential_inside_valid_rl_graph_fails(tmp_path: Path):
    """Codex finding 3 reproducer: inject sk_live_... into an existing Alert node in
    scenario 04's Relate DB and update its SHA-256 digest in answers.jsonl so digest
    verification still succeeds — the validator must still reject the leaked secret."""
    copy_dir = _copy_scenario(tmp_path, "04-red-herring-alert")
    rl_path = copy_dir / "evidence" / "path_0001.rl"
    db = relate.connect(str(rl_path))
    try:
        db.execute(
            "MATCH (a:Alert) SET a.audit_secret = $secret",
            {"secret": "sk_live_UNLISTED_REVIEW_TOKEN"},
        ).consume()
    finally:
        db.close()

    # Update digest in answers.jsonl so verify_evidence would pass
    new_sha = hashlib.sha256(rl_path.read_bytes()).hexdigest()
    ans_path = copy_dir / "evidence" / "answers.jsonl"
    rec = json.loads(ans_path.read_text(encoding="utf-8").splitlines()[-1])
    rec["path_subgraph_sha256"] = new_sha
    ans_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    assert verify_evidence(ans_path) == 0

    with pytest.raises(AssertionError, match="credential in"):
        validate_scenario_dir(copy_dir)


@pytest.mark.parametrize(
    "label,payload,pattern",
    [
        ("bad_email", {"type": "system", "note": "contact alice@corp.io"}, "disallowed email"),
        ("macos_home", {"type": "system", "note": "/Users/alice/secret"}, "disallowed local home path"),
        ("linux_home", {"type": "system", "note": "/home/bob/secret"}, "disallowed local home path"),
        ("bad_url_host", {"type": "system", "note": "https://internal.corp.net/api"}, "disallowed URL host"),
        ("bad_bare_host", {"type": "system", "hostname": "private.corp.net"}, "disallowed bare host"),
    ],
)
def test_mutation_disallowed_identifiers_fail(tmp_path: Path, label: str, payload: dict, pattern: str):
    copy_dir = _copy_scenario(tmp_path / label, "04-red-herring-alert")
    t_path = copy_dir / "transcript.jsonl"
    t_path.write_text(
        t_path.read_text(encoding="utf-8") + json.dumps(payload) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match=pattern):
        validate_scenario_dir(copy_dir)
