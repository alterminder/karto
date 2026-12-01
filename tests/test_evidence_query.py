"""The local, read-only ``evidence_query`` tool and its derived index."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path

import pytest
from fastmcp import Client

import relate

from karto.config import build_runtime
import karto.evidence as evidence_module
from karto.evidence import (
    INDEX_FILE,
    MAX_FILE_BYTES,
    MAX_RESULT_PATHS,
    MAX_RESULT_RUNS,
    NOTE,
    EvidenceError,
    EvidenceIndex,
    EvidenceQueryTool,
)
from karto.handoff_bundle import verify_bundle

ROOT = Path(__file__).resolve().parents[1]
RUN_A = "a" * 32
RUN_B = "b" * 32


def _write_run(root: Path, run_id: str, answers, tamper=None, claim_extra=None, schema=1):
    """Write closed path exports and their digest-bearing answer records."""
    directory = root / run_id
    directory.mkdir(parents=True, exist_ok=True)
    lines = []
    for position, answer in enumerate(answers, 1):
        path_file = directory / f"path_{position:04d}.rl"
        db = relate.connect(str(path_file))
        for node_type, key in zip(answer["types"], answer["keys"]):
            db.execute(
                f"MERGE (n:`{node_type}` {{key: $key}})", {"key": key}
            ).consume()
        db.execute(
            "MERGE (m:LedgerMeta {key: 'ledger'}) SET m.schema_version = $schema",
            {"schema": schema},
        ).consume()
        db.close()
        digest = hashlib.sha256(path_file.read_bytes()).hexdigest()
        claimed = [
            {"type": node_type, "key": key}
            for node_type, key in zip(answer["types"], answer["keys"])
        ]
        if claim_extra == position:
            claimed.append({"type": "Pod", "key": "shop/invented"})
        record = {
            "schema_version": schema,
            "record": "answer_path",
            "found": answer.get("outcome", "found") == "found",
            "partial": answer.get("outcome", "found") == "partial",
            "answered_at": answer.get("answered_at", "2026-11-15T10:00:00Z"),
            "path_subgraph_file": f"path_{position:04d}.rl",
            "path_subgraph_sha256": digest,
            "nodes": claimed,
        }
        if "summary" in answer:
            record["summary"] = answer["summary"]
        if "hints" in answer:
            record["hints"] = answer["hints"]
        lines.append(json.dumps(record, sort_keys=True))
        if tamper == position:
            path_file.write_bytes(path_file.read_bytes() + b"tampered")
    (directory / "answers.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _paths_answer(types, keys, **answer):
    return {"types": types, "keys": keys, **answer}


def test_record_query_lists_past_runs_their_paths_and_dates(tmp_path):
    _write_run(
        tmp_path,
        RUN_A,
        [
            _paths_answer(
                ["PullRequest", "Commit"],
                ["42", "abc123"],
                answered_at="2026-11-15T10:00:00Z",
            )
        ],
    )
    _write_run(
        tmp_path,
        RUN_B,
        [
            _paths_answer(
                ["Alert", "Pod", "PullRequest"],
                ["CheckoutHigh5xx/shop/checkout", "shop/checkout", "42"],
                answered_at="2026-11-16T09:00:00Z",
            )
        ],
    )
    index = EvidenceIndex.load(tmp_path, data_dir=tmp_path / "data")
    tool = EvidenceQueryTool(index)
    answer = tool(record="PullRequest:42")
    assert answer["note"] == NOTE
    assert "dated observation, not current state" in answer["note"]
    assert answer["run_count"] == 2
    assert [run["run_id"] for run in answer["runs"]] == [RUN_B, RUN_A]
    first = answer["runs"][0]["paths"][0]
    assert first["types"] == ["Alert", "Pod", "PullRequest"]
    assert first["keys"] == [
        "CheckoutHigh5xx/shop/checkout",
        "shop/checkout",
        "42",
    ]
    assert first["linked_at"] == "2026-11-16T09:00:00Z"
    # Nothing else links the record.
    assert tool(record="Pod:shop/other")["runs"] == []


def test_type_with_filter_matches_names_and_numbers(tmp_path):
    _write_run(
        tmp_path,
        RUN_A,
        [
            _paths_answer(
                ["Alert", "Pod"],
                ["CheckoutHigh5xx/shop/checkout", "shop/checkout"],
            ),
            _paths_answer(["PullRequest", "Commit"], ["42", "abc123"]),
        ],
    )
    _write_run(
        tmp_path,
        RUN_B,
        [
            _paths_answer(["PullRequest"], ["demo/shop#42"]),
            _paths_answer(["PullRequest"], ["demo/shop#142"]),
            _paths_answer(["PullRequest"], ["alterminder/homelab#42"]),
        ],
        schema=2,
    )
    tool = EvidenceQueryTool(EvidenceIndex.load(tmp_path))
    # An Alert name matches the '/'-separated key prefixes.
    by_name = tool(type="Alert", filter="CheckoutHigh5xx")
    assert by_name["query"] == {"type": "Alert", "match": "filter"}
    assert by_name["path_count"] == 1
    assert by_name["runs"][0]["paths"][0]["keys"][0] == "CheckoutHigh5xx/shop/checkout"
    by_number = tool(type="PullRequest", filter="42")
    assert by_number["path_count"] == 3
    assert {
        path["keys"][0] for run in by_number["runs"] for path in run["paths"]
    } == {"42", "demo/shop#42", "alterminder/homelab#42"}
    assert tool(type="PullRequest", filter="142")["path_count"] == 1
    assert tool(type="PullRequest", filter="43")["runs"] == []
    assert tool(type="Alert", filter="CheckoutHigh5yy")["runs"] == []


@pytest.mark.parametrize(
    "label,separator,short_key,unique_key",
    [("PullRequest", "#", "42", "7"), ("Commit", "@", "abc123", "def456")],
)
def test_ambiguous_short_record_keys_return_candidates_not_both_repositories(
    tmp_path, label, separator, short_key, unique_key
):
    app_key = f"demo/shop{separator}{short_key}"
    config_key = f"alterminder/homelab{separator}{short_key}"
    unique_qualified = f"demo/shop{separator}{unique_key}"
    _write_run(
        tmp_path,
        RUN_A,
        [_paths_answer([label], [app_key]), _paths_answer([label], [unique_qualified])],
        schema=2,
    )
    _write_run(
        tmp_path,
        RUN_B,
        [_paths_answer([label], [config_key])],
        schema=2,
    )
    _write_run(
        tmp_path,
        "c" * 32,
        [_paths_answer([label], [app_key]), _paths_answer([label], [unique_qualified])],
        schema=2,
    )
    tool = EvidenceQueryTool(EvidenceIndex.load(tmp_path))

    ambiguous = tool(record=f"{label}:{short_key}")
    assert ambiguous["runs"] == []
    assert ambiguous["run_count"] == 0
    assert ambiguous["path_count"] == 0
    assert ambiguous["candidates"] == [f"{label}:{config_key}", f"{label}:{app_key}"]
    assert f"{label}:{config_key}" in ambiguous["hint"]
    assert f"{label}:{app_key}" in ambiguous["hint"]

    one = tool(record=f"{label}:{config_key}")
    assert [run["run_id"] for run in one["runs"]] == [RUN_B]
    both = tool(record=f"{label}:{app_key}")
    assert {run["run_id"] for run in both["runs"]} == {RUN_A, "c" * 32}

    unique = tool(record={"type": label, "key": unique_key})
    assert {run["run_id"] for run in unique["runs"]} == {RUN_A, "c" * 32}
    assert unique["path_count"] == 2
    assert all(
        path["keys"] == [unique_qualified]
        for run in unique["runs"]
        for path in run["paths"]
    )


@pytest.mark.parametrize(
    "label,short_key,qualified_key",
    [("PullRequest", "42", "demo/shop#42"), ("Commit", "abc123", "demo/shop@abc123")],
)
def test_exact_record_identity_wins_over_short_key_qualification(
    tmp_path, label, short_key, qualified_key
):
    _write_run(tmp_path, RUN_A, [_paths_answer([label], [short_key])])
    _write_run(
        tmp_path,
        RUN_B,
        [_paths_answer([label], [qualified_key])],
        schema=2,
    )
    tool = EvidenceQueryTool(EvidenceIndex.load(tmp_path))
    answer = tool(record=f"{label}:{short_key}")
    assert [run["run_id"] for run in answer["runs"]] == [RUN_A]


def test_tampered_files_and_claims_are_ignored(tmp_path):
    _write_run(
        tmp_path,
        RUN_A,
        [_paths_answer(["PullRequest"], ["42"])],
        tamper=1,
    )
    _write_run(
        tmp_path,
        RUN_B,
        [_paths_answer(["PullRequest"], ["42"])],
    )
    index = EvidenceIndex.load(tmp_path)
    tool = EvidenceQueryTool(index)
    answer = tool(record="PullRequest:42")
    # The tampered export is never indexed; the intact run still is.
    assert [run["run_id"] for run in answer["runs"]] == [RUN_B]
    assert any(f"{RUN_A}:" in note and "skipped" in note for note in index.notes)
    # An answer whose claimed records are not inside its verified export is
    # dropped as tampered too.
    root2 = tmp_path / "more"
    _write_run(root2, RUN_A, [_paths_answer(["PullRequest"], ["42"])], claim_extra=1)
    index2 = EvidenceIndex.load(root2)
    assert EvidenceQueryTool(index2)(record="PullRequest:42")["runs"] == []


def test_run_directories_require_valid_run_ids(tmp_path):
    _write_run(tmp_path, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    for bad in ("not-a-run-id", "A" * 32, "c" * 31, "c" * 33, "DROP TABLE runs"):
        _write_run(tmp_path, bad, [_paths_answer(["PullRequest"], ["42"])])
    # A file named like a run id is not a run directory either.
    (tmp_path / ("d" * 32)).write_text("not a directory", encoding="utf-8")
    index = EvidenceIndex.load(tmp_path)
    assert {entry.run_id for entry in index.paths} == {RUN_A}


def test_corrupt_lines_bounds_and_result_caps(tmp_path):
    directory = tmp_path / RUN_A
    _write_run(tmp_path, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    answers = directory / "answers.jsonl"
    good = answers.read_text(encoding="utf-8")
    # One corrupt line and one claim without a digest: both skipped with a note.
    missing_digest = json.dumps(
        {
            "schema_version": 1,
            "record": "answer_path",
            "found": True,
            "nodes": [{"type": "PullRequest", "key": "42"}],
            "path_subgraph_file": "path_0002.rl",
        },
        sort_keys=True,
    )
    answers.write_text(good + "not json\n" + missing_digest + "\n", encoding="utf-8")
    index = EvidenceIndex.load(tmp_path)
    assert len(index.paths) == 1
    assert any("2 unverified or corrupt record(s)" in note for note in index.notes)
    # A not-found answer teaches no path and is not counted as corrupt.
    answers.write_text(
        good
        + json.dumps({"schema_version": 1, "record": "answer_path", "found": False})
        + "\n",
        encoding="utf-8",
    )
    index = EvidenceIndex.load(tmp_path)
    assert len(index.paths) == 1
    assert index.notes == []
    # An oversized answers.jsonl is a bound, never trusted or read whole.
    big = tmp_path / "oversized"
    _write_run(big, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    (big / RUN_A / "answers.jsonl").write_bytes(b"{" * (MAX_FILE_BYTES + 1))
    index = EvidenceIndex.load(big)
    assert index.paths == []
    assert any("size limit" in note for note in index.notes)
    # Result caps: more matching runs than the cap is truncated, not endless.
    capped = tmp_path / "capped"
    for i in range(MAX_RESULT_RUNS + 1):
        _write_run(capped, f"{i:032x}", [_paths_answer(["PullRequest"], ["42"])])
    answer = EvidenceQueryTool(EvidenceIndex.load(capped))(record="PullRequest:42")
    assert answer["run_count"] == MAX_RESULT_RUNS
    assert answer["truncated"] is True


def test_derived_index_is_written_under_the_data_dir_and_rebuildable(tmp_path):
    _write_run(tmp_path, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    data_dir = tmp_path / "data"
    index = EvidenceIndex.load(tmp_path, data_dir=data_dir)
    target = data_dir / INDEX_FILE
    lines = [json.loads(line) for line in target.read_text().splitlines()]
    assert len(lines) == 1
    assert lines[0] == {
        "schema_version": 2,
        "record": "evidence_path",
        "run_id": RUN_A,
        "types": ["PullRequest"],
        "keys": ["42"],
        "outcome": "found",
        "linked_at": "2026-11-15T10:00:00Z",
    }
    # Derived only: delete it and the next start rebuilds it from the runs.
    target.unlink()
    EvidenceIndex.load(tmp_path, data_dir=data_dir)
    assert target.exists()


def test_input_validation_never_echoes_values():
    tool = EvidenceQueryTool(EvidenceIndex())
    for kwargs in (
        {},
        {"record": "PullRequest:42", "type": "PullRequest"},
        {"record": "PullRequest:42", "filter": "42"},
        {"type": "PullRequest"},
        {"type": "PullRequest", "filter": ""},
        {"type": "PullRequest", "filter": 42},
    ):
        with pytest.raises(EvidenceError):
            tool(**kwargs)
    with pytest.raises(ValueError) as excinfo:
        tool(record="PullRequest")
    assert "PullRequest" not in str(excinfo.value)


def test_symlinked_files_are_never_followed(tmp_path):
    # A symlink swap after the run was written must not smuggle content in:
    # the reader follows no symlink, even to a byte-identical copy.
    _write_run(tmp_path, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    export = tmp_path / RUN_A / "path_0001.rl"
    export.rename(export.with_suffix(".rl.real"))
    export.symlink_to(export.with_suffix(".rl.real"))
    index = EvidenceIndex.load(tmp_path)
    assert index.paths == []
    assert any("skipped" in note for note in index.notes)
    # The same for answers.jsonl itself.
    root2 = tmp_path / "more"
    _write_run(root2, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    answers = root2 / RUN_A / "answers.jsonl"
    answers.rename(answers.with_name("answers.jsonl.real"))
    answers.symlink_to(answers.with_name("answers.jsonl.real"))
    index2 = EvidenceIndex.load(root2)
    assert index2.paths == []
    assert any("skipped" in note for note in index2.notes)
    # A run directory that is itself a symlink is not a run directory.
    root3 = tmp_path / "linked"
    _write_run(tmp_path / "elsewhere", RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    root3.mkdir()
    (root3 / RUN_A).symlink_to(tmp_path / "elsewhere" / RUN_A, target_is_directory=True)
    assert EvidenceIndex.load(root3).paths == []


def test_verified_bytes_are_copied_and_the_original_never_reopened(tmp_path, monkeypatch):
    # The digest is checked over bytes read through one fd; the store is then
    # opened from a private copy of exactly those bytes, never by re-opening
    # the original path (a swapped file cannot pass the digest and get read).
    _write_run(tmp_path, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    export = tmp_path / RUN_A / "path_0001.rl"
    opened: list[str] = []
    real_connect = evidence_module.relate.connect

    def spy(database, *args, **kwargs):
        opened.append(str(database))
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(evidence_module.relate, "connect", spy)
    index = EvidenceIndex.load(tmp_path)
    assert len(index.paths) == 1
    assert opened, "the verified export must be opened from a copy"
    assert all(Path(name) != export for name in opened)
    assert all(RUN_A not in Path(name).parts for name in opened)


def test_index_is_cached_until_the_evidence_changes(tmp_path, monkeypatch):
    # Runtimes share one index: it is rebuilt only when the evidence changes
    # (a new run, or new answers in a run), never on every session swap.
    calls: list[str] = []
    real_read = evidence_module.read_run_evidence

    def counting(directory, run_id):
        calls.append(run_id)
        return real_read(directory, run_id)

    monkeypatch.setattr(evidence_module, "read_run_evidence", counting)
    _write_run(tmp_path, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    EvidenceIndex.load(tmp_path)
    assert calls == [RUN_A]
    EvidenceIndex.load(tmp_path)
    assert calls == [RUN_A]  # cached: nothing changed
    _write_run(tmp_path, RUN_B, [_paths_answer(["PullRequest"], ["42"])])
    EvidenceIndex.load(tmp_path)
    # A new run rebuilds the index (every run is re-read into it).
    assert sorted(calls) == [RUN_A, RUN_A, RUN_B]
    before = len(calls)
    answers = tmp_path / RUN_A / "answers.jsonl"
    answers.write_text(
        answers.read_text()
        + json.dumps({"schema_version": 1, "record": "answer_path", "found": False})
        + "\n"
    )
    EvidenceIndex.load(tmp_path)
    assert len(calls) == before + 2  # new answers in a run rebuild too


def test_swapped_path_file_is_reverified(tmp_path):
    # The cache is keyed on every path file's stat too: a swapped export is
    # re-verified, never trusted from the cache.
    _write_run(tmp_path, RUN_A, [_paths_answer(["PullRequest"], ["42"])])
    index = EvidenceIndex.load(tmp_path)
    assert len(index.paths) == 1
    export = tmp_path / RUN_A / "path_0001.rl"
    # Same answers.jsonl and digest: only the export changed (tampered).
    export.write_bytes(export.read_bytes() + b"tampered")
    index = EvidenceIndex.load(tmp_path)
    assert index.paths == []
    assert any("skipped" in note for note in index.notes)


def test_evidence_query_reads_what_the_ledger_writes(tmp_path):
    runtime = build_runtime(ROOT / "proxy.yaml", evidence_root=tmp_path)

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("kubernetes_pods_list", {})
            result = await client.call_tool(
                "graph_path", {"start": "PullRequest:42", "end_type": "Pod"}
            )
            return result.structured_content

    try:
        asyncio.run(scenario())
    finally:
        runtime.close()
    index = EvidenceIndex.load(tmp_path, data_dir=tmp_path / "data")
    # The old short key still queries the repository-qualified records.
    answer = EvidenceQueryTool(index)(record="PullRequest:42")
    assert answer["run_count"] == 1
    path = answer["runs"][0]["paths"][0]
    assert path["types"] == ["PullRequest", "Commit", "ImageTag", "Pod"]
    assert path["keys"][0] == "demo/shop#42"
    assert path["outcome"] == "found"
    assert path["linked_at"]


# -- free-text (BM25) search over the same verified runs ---------------------


def _write_bundle(root: Path, run_id: str, scope_id: str, brief: str, path_file="path_0001.rl"):
    """A handoff bundle in the writer's on-disk shape (manifest digests)."""
    bundle = root / run_id / "handoff" / scope_id
    bundle.mkdir(parents=True, exist_ok=True)
    source = root / run_id / path_file
    data = source.read_bytes()
    (bundle / path_file).write_bytes(data)
    (bundle / "brief.md").write_text(brief, encoding="utf-8")
    (bundle / "mcp.json").write_text("{}\n", encoding="utf-8")
    manifest = {
        "run_id": run_id,
        "scope_id": scope_id,
        "generation": 1,
        "created_at": "2026-11-19T18:00:00Z",
        "action_targets": [],
        "files": [
            {"name": name, "sha256": hashlib.sha256((bundle / name).read_bytes()).hexdigest()}
            for name in ("brief.md", path_file, "mcp.json")
        ],
    }
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_text_query_ranks_a_relevant_brief_over_unrelated_runs(tmp_path):
    _write_run(
        tmp_path,
        RUN_A,
        [_paths_answer(["Pod"], ["shop/checkout"], summary="linked: Pod shop/checkout (1 nodes, 0 hops)")],
    )
    _write_bundle(
        tmp_path, RUN_A, "f" * 32,
        "# Fix brief\n\n## Proposed change and verification\n\n"
        "checkout keeps restarting OOMKilled against its 128Mi memory limit; "
        "inspect previous container logs before any revert.",
    )
    _write_run(
        tmp_path,
        RUN_B,
        [
            _paths_answer(
                ["Certificate"],
                ["shop/payments-tls"],
                summary="linked: Certificate shop/payments-tls renewalbackoff (1 nodes, 0 hops)",
            )
        ],
    )
    tool = EvidenceQueryTool(EvidenceIndex.load(tmp_path))
    answer = tool(text="checkout keeps restarting OOMKilled")
    assert answer["query"] == {"match": "text"}
    assert answer["note"] == NOTE
    assert answer["runs"][0]["run_id"] == RUN_A
    match = answer["runs"][0]["matches"][0]
    assert match["kind"] == "fix_brief"
    assert match["scope_id"] == "f" * 32
    assert match["saved_at"] == "2026-11-19T18:00:00Z"
    assert "OOMKilled" in match["snippet"]
    assert match["score"] > 0
    # The unrelated certificate run does not match at all.
    assert RUN_B not in {run["run_id"] for run in answer["runs"]}
    # A summary written by _write_run is indexed and searchable on its own.
    by_summary = tool(text="renewalbackoff")
    assert by_summary["runs"][0]["run_id"] == RUN_B
    assert by_summary["runs"][0]["matches"][0]["kind"] == "answer_path"
    assert "renewalbackoff" in by_summary["runs"][0]["matches"][0]["snippet"]
    # A hint of a verified answer is searchable too.
    hints = [{"hint": "no Ingress linked to Certificate shop/payments-tls", "type": "Ingress"}]
    directory = tmp_path / RUN_B
    line = json.loads((directory / "answers.jsonl").read_text())
    line["hints"] = hints
    (directory / "answers.jsonl").write_text(json.dumps(line) + "\n")
    by_hint = EvidenceQueryTool(EvidenceIndex.load(tmp_path))(text="Ingress certificate")
    assert by_hint["runs"][0]["run_id"] == RUN_B
    assert by_hint["runs"][0]["matches"][0]["kind"] == "answer_path"
    assert "Ingress" in by_hint["runs"][0]["matches"][0]["snippet"]


def test_text_query_never_indexes_tampered_exports_or_their_briefs(tmp_path):
    _write_run(tmp_path, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_bundle(
        tmp_path, RUN_A, "f" * 32,
        "## Proposed change and verification\n\ncheckout OOMKilled memory limit",
    )
    # Tamper the run's export: neither the path nor its brief is indexed.
    export = tmp_path / RUN_A / "path_0001.rl"
    export.write_bytes(export.read_bytes() + b"tampered")
    index = EvidenceIndex.load(tmp_path)
    assert index.paths == []
    assert index.briefs == []
    assert EvidenceQueryTool(index)(text="checkout OOMKilled")["runs"] == []
    # A tampered brief inside an otherwise intact bundle is refused by the
    # manifest digest, while the verified answer path stays searchable.
    root2 = tmp_path / "more"
    _write_run(root2, RUN_B, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_bundle(root2, RUN_B, "f" * 32, "## Proposed change and verification\n\ncheckout OOMKilled")
    brief = root2 / RUN_B / "handoff" / ("f" * 32) / "brief.md"
    brief.write_text(brief.read_text() + "\nsmuggled", encoding="utf-8")
    tool2 = EvidenceQueryTool(EvidenceIndex.load(root2))
    kinds = {m["kind"] for run in tool2(text="checkout OOMKilled")["runs"] for m in run["matches"]}
    assert kinds == {"answer_path"}


def test_text_query_brief_boundary_regressions(tmp_path, monkeypatch):
    import karto.handoff_bundle as handoff_bundle

    # 1. Removing brief.md from manifest.json must refuse the bundle and never
    # admit an arbitrary on-disk brief.md.
    root_no_brief = tmp_path / "no_brief_manifest"
    _write_run(root_no_brief, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_bundle(
        root_no_brief, RUN_A, "f" * 32,
        "## Proposed change and verification\n\nunlistedbriefsecret",
    )
    bundle_dir = root_no_brief / RUN_A / "handoff" / ("f" * 32)
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"] = [e for e in manifest["files"] if e["name"] != "brief.md"]
    (bundle_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="brief.md"):
        verify_bundle(bundle_dir)
    index_no_brief = EvidenceIndex.load(root_no_brief)
    assert index_no_brief.briefs == []
    assert EvidenceQueryTool(index_no_brief)(text="unlistedbriefsecret")["runs"] == []

    # 2. The exact brief.md bytes from the anchored verification read are
    # indexed without reopening brief.md (a deterministic swap right after the
    # digest-verified read cannot substitute replacement text).
    root_swap = tmp_path / "swap_after_verify"
    _write_run(root_swap, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_bundle(
        root_swap, RUN_A, "f" * 32,
        "## Proposed change and verification\n\nverified_single_read_proposal",
    )
    swap_brief = root_swap / RUN_A / "handoff" / ("f" * 32) / "brief.md"
    real_read_at = handoff_bundle._read_at
    brief_reads = []

    def swap_after_read(parent_fd, name, limit):
        data = real_read_at(parent_fd, name, limit)
        if name == "brief.md":
            brief_reads.append(name)
            swap_brief.write_text(
                "## Proposed change and verification\n\nswapped_unverified_replacement",
                encoding="utf-8",
            )
        return data

    monkeypatch.setattr(handoff_bundle, "_read_at", swap_after_read)
    index_swap = EvidenceIndex.load(root_swap)
    monkeypatch.setattr(handoff_bundle, "_read_at", real_read_at)
    assert brief_reads == ["brief.md"]
    tool_swap = EvidenceQueryTool(index_swap)
    assert tool_swap(text="verified_single_read_proposal")["run_count"] == 1
    assert tool_swap(text="swapped_unverified_replacement")["runs"] == []

    # 3. Symlinked bundle directory, handoff directory, or brief.md are refused
    # (never resolved before the O_NOFOLLOW verifier).
    root_sym = tmp_path / "symlink_bundle"
    outside_root = tmp_path / "outside_store"
    _write_run(root_sym, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_run(outside_root, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_bundle(
        outside_root, RUN_A, "f" * 32,
        "## Proposed change and verification\n\nexternalsymlinkedbundle",
    )
    handoff_dir = root_sym / RUN_A / "handoff"
    handoff_dir.mkdir(parents=True, exist_ok=True)
    (handoff_dir / ("f" * 32)).symlink_to(
        outside_root / RUN_A / "handoff" / ("f" * 32), target_is_directory=True
    )
    index_sym = EvidenceIndex.load(root_sym)
    assert index_sym.briefs == []
    assert EvidenceQueryTool(index_sym)(text="externalsymlinkedbundle")["runs"] == []

    # Symlinked handoff directory itself.
    root_sym_handoff = tmp_path / "symlink_handoff"
    _write_run(root_sym_handoff, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    (root_sym_handoff / RUN_A / "handoff").symlink_to(
        outside_root / RUN_A / "handoff", target_is_directory=True
    )
    assert EvidenceIndex.load(root_sym_handoff).briefs == []

    # Symlinked brief.md inside a real bundle directory with a matching digest.
    root_sym_brief = tmp_path / "symlink_brief"
    _write_run(root_sym_brief, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_bundle(
        root_sym_brief, RUN_A, "f" * 32,
        "## Proposed change and verification\n\nsymlinkedbriefcontent",
    )
    brief_file = root_sym_brief / RUN_A / "handoff" / ("f" * 32) / "brief.md"
    outside_brief = tmp_path / "outside_brief.md"
    outside_brief.write_bytes(brief_file.read_bytes())
    brief_file.unlink()
    brief_file.symlink_to(outside_brief)
    assert EvidenceIndex.load(root_sym_brief).briefs == []

    # 4. Bundle path copy must match an accepted run export by SHA-256 digest,
    # not just by filename.
    root_mismatch = tmp_path / "bundle_path_digest_mismatch"
    _write_run(root_mismatch, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_bundle(
        root_mismatch, RUN_A, "f" * 32,
        "## Proposed change and verification\n\nunrelatedpathbytesbrief",
    )
    mismatch_bundle = root_mismatch / RUN_A / "handoff" / ("f" * 32)
    unrelated_bytes = b"unrelated path export bytes"
    (mismatch_bundle / "path_0001.rl").write_bytes(unrelated_bytes)
    mismatch_manifest = json.loads((mismatch_bundle / "manifest.json").read_text(encoding="utf-8"))
    for entry in mismatch_manifest["files"]:
        if entry["name"] == "path_0001.rl":
            entry["sha256"] = hashlib.sha256(unrelated_bytes).hexdigest()
    (mismatch_bundle / "manifest.json").write_text(json.dumps(mismatch_manifest), encoding="utf-8")
    # The bundle is internally self-consistent, but its path digest is not an
    # accepted export of RUN_A.
    verify_bundle(mismatch_bundle)
    index_mismatch = EvidenceIndex.load(root_mismatch)
    assert index_mismatch.briefs == []
    assert EvidenceQueryTool(index_mismatch)(text="unrelatedpathbytesbrief")["runs"] == []

    # A bundle whose path copy matches a run export that failed the node-identity
    # cross-check (claim_extra) is also rejected.
    root_claim_extra = tmp_path / "bundle_claim_extra"
    _write_run(
        root_claim_extra,
        RUN_A,
        [
            _paths_answer(["Pod"], ["shop/checkout"]),
            _paths_answer(["Pod"], ["shop/payments"]),
        ],
        claim_extra=2,
    )
    _write_bundle(
        root_claim_extra,
        RUN_A,
        "f" * 32,
        "## Proposed change and verification\n\nclaimextrabriefproposal",
        path_file="path_0002.rl",
    )
    index_extra = EvidenceIndex.load(root_claim_extra)
    assert len(index_extra.paths) == 1
    assert index_extra.briefs == []
    assert EvidenceQueryTool(index_extra)(text="claimextrabriefproposal")["runs"] == []


def test_text_query_redacts_untrusted_saved_prose_at_search_boundary(tmp_path):
    bearer_secret = "reviewsecretABC123"
    gh_secret = "ghp_" + "a" * 30
    _write_run(
        tmp_path,
        RUN_A,
        [
            _paths_answer(
                ["Pod"],
                ["shop/checkout"],
                summary=f"checkout authorization Bearer {bearer_secret}",
                hints=[{"hint": f" inspect token {gh_secret} before retry", "type": "Pod"}],
            )
        ],
    )
    _write_bundle(
        tmp_path, RUN_A, "f" * 32,
        "## Proposed change and verification\n\n"
        f"checkout OOMKilled; header Bearer {bearer_secret} and pat {gh_secret} "
        "and cgroup [REDACTED] jumped past its limit.",
    )
    tool = EvidenceQueryTool(EvidenceIndex.load(tmp_path))
    by_prose = tool(text="checkout authorization OOMKilled")
    assert by_prose["run_count"] == 1
    snippets = [m["snippet"] for m in by_prose["runs"][0]["matches"]]
    assert len(snippets) == 2
    for snippet in snippets:
        assert "[REDACTED]" in snippet
        assert bearer_secret not in snippet
        assert gh_secret not in snippet
    # Secrets were scrubbed before indexing, so querying for the secret values
    # themselves never matches.
    assert tool(text=bearer_secret)["runs"] == []
    assert tool(text=gh_secret)["runs"] == []


def test_cached_index_invalidates_on_in_place_bundle_edits_and_retains_search_on_hits(
    tmp_path,
):
    _write_run(tmp_path, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    _write_bundle(
        tmp_path, RUN_A, "f" * 32,
        "## Proposed change and verification\n\ninitialproposalterm",
    )
    first = EvidenceIndex.load(tmp_path)
    assert EvidenceQueryTool(first)(text="initialproposalterm")["run_count"] == 1
    search_first = first._search
    assert search_first is not None

    # Cache hit when nothing changed: same EvidenceIndex and same _search store.
    second = EvidenceIndex.load(tmp_path)
    assert second is first
    assert second._search is search_first

    # In-place edit to brief.md without updating manifest.json invalidates the
    # cache and excludes the tampered bundle on reload.
    bundle = tmp_path / RUN_A / "handoff" / ("f" * 32)
    brief = bundle / "brief.md"
    brief.write_text(
        "## Proposed change and verification\n\ntamperedinplacebrief",
        encoding="utf-8",
    )
    tampered = EvidenceIndex.load(tmp_path)
    assert tampered is not first
    assert tampered.briefs == []
    assert EvidenceQueryTool(tampered)(text="initialproposalterm")["runs"] == []
    assert EvidenceQueryTool(tampered)(text="tamperedinplacebrief")["runs"] == []

    # Valid in-place proposal + manifest update is picked up on reload.
    _write_bundle(
        tmp_path, RUN_A, "f" * 32,
        "## Proposed change and verification\n\nupdatedvalidproposalterm",
    )
    updated = EvidenceIndex.load(tmp_path)
    assert len(updated.briefs) == 1
    assert EvidenceQueryTool(updated)(text="updatedvalidproposalterm")["run_count"] == 1

    # In-place edit to manifest.json alone (removing brief.md entry while
    # leaving brief.md untouched) invalidates the cache and excludes the brief.
    manifest_path = bundle / "manifest.json"
    saved_manifest = manifest_path.read_text(encoding="utf-8")
    manifest_obj = json.loads(saved_manifest)
    manifest_obj["files"] = [e for e in manifest_obj["files"] if e["name"] != "brief.md"]
    manifest_path.write_text(json.dumps(manifest_obj), encoding="utf-8")
    manifest_tampered = EvidenceIndex.load(tmp_path)
    assert manifest_tampered.briefs == []
    assert EvidenceQueryTool(manifest_tampered)(text="updatedvalidproposalterm")["runs"] == []

    # Restoring manifest.json and tampering the bundle's path file in place
    # also invalidates and excludes it.
    manifest_path.write_text(saved_manifest, encoding="utf-8")
    assert len(EvidenceIndex.load(tmp_path).briefs) == 1
    (bundle / "path_0001.rl").write_bytes(b"corrupted bundle path copy")
    path_tampered = EvidenceIndex.load(tmp_path)
    assert path_tampered.briefs == []
    assert EvidenceQueryTool(path_tampered)(text="updatedvalidproposalterm")["runs"] == []


def test_text_query_indexes_briefs_past_400_without_corpus_truncation(tmp_path):
    # 25 runs x 20 briefs = 500 verified briefs (> 400). Seed one verified
    # export and reuse its bytes so all 25 runs verify cleanly.
    seed = tmp_path / "seed"
    _write_run(seed, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    path_bytes = (seed / RUN_A / "path_0001.rl").read_bytes()
    answers_bytes = (seed / RUN_A / "answers.jsonl").read_bytes()
    mcp_bytes = b"{}\n"
    mcp_sha = hashlib.sha256(mcp_bytes).hexdigest()
    path_sha = hashlib.sha256(path_bytes).hexdigest()

    corpus = tmp_path / "corpus"
    for run_idx in range(25):
        run_id = f"{run_idx + 1:032x}"
        run_dir = corpus / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "path_0001.rl").write_bytes(path_bytes)
        (run_dir / "answers.jsonl").write_bytes(answers_bytes)
        for brief_idx in range(20):
            scope_id = f"{brief_idx + 1:032x}"
            number = run_idx * 20 + brief_idx + 1
            marker = "brief500uniqueterm" if number == 500 else f"commonbrief{number}"
            brief_bytes = (
                f"## Proposed change and verification\n\n{marker}\n".encode("utf-8")
            )
            bundle = run_dir / "handoff" / scope_id
            bundle.mkdir(parents=True)
            (bundle / "path_0001.rl").write_bytes(path_bytes)
            (bundle / "brief.md").write_bytes(brief_bytes)
            (bundle / "mcp.json").write_bytes(mcp_bytes)
            manifest = {
                "run_id": run_id,
                "scope_id": scope_id,
                "generation": 1,
                "created_at": "2026-11-19T18:00:00Z",
                "action_targets": [],
                "files": [
                    {"name": "brief.md", "sha256": hashlib.sha256(brief_bytes).hexdigest()},
                    {"name": "path_0001.rl", "sha256": path_sha},
                    {"name": "mcp.json", "sha256": mcp_sha},
                ],
            }
            (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Ensure the 500th brief lives in the oldest run (scanned last).
    for run_idx in range(25):
        run_id = f"{run_idx + 1:032x}"
        ts = 1_700_000_000 - run_idx * 60
        os.utime(corpus / run_id, (ts, ts))

    index = EvidenceIndex.load(corpus)
    assert len(index.briefs) == 500
    answer = EvidenceQueryTool(index)(text="brief500uniqueterm")
    assert answer["run_count"] == 1
    assert answer["runs"][0]["run_id"] == f"{25:032x}"
    assert answer["runs"][0]["matches"][0]["scope_id"] == f"{20:032x}"
    assert "brief500uniqueterm" in answer["runs"][0]["matches"][0]["snippet"]


def test_text_query_stops_before_creating_empty_run_entries_at_match_cap(tmp_path):
    # 70 high-scoring paths in RUN_A followed by a lower-scoring matching path
    # in RUN_B: once RUN_A exhausts MAX_RESULT_PATHS (50), RUN_B must not be
    # appended with an empty matches list.
    _write_run(
        tmp_path,
        RUN_A,
        [
            _paths_answer(
                ["Pod"],
                [f"shop/checkout-{i}"],
                summary="captargetterm captargetterm captargetterm",
            )
            for i in range(70)
        ],
    )
    _write_run(
        tmp_path,
        RUN_B,
        [
            _paths_answer(
                ["Pod"],
                ["shop/other"],
                summary="captargetterm " + " ".join(f"fillerword{i}" for i in range(40)),
            )
        ],
    )
    answer = EvidenceQueryTool(EvidenceIndex.load(tmp_path))(text="captargetterm")
    assert answer["match_count"] == MAX_RESULT_PATHS
    assert answer["truncated"] is True
    assert answer["run_count"] == 1
    assert [run["run_id"] for run in answer["runs"]] == [RUN_A]
    assert len(answer["runs"][0]["matches"]) == MAX_RESULT_PATHS
    assert all(run["matches"] for run in answer["runs"])


def test_text_query_empty_store_no_match_and_validation(tmp_path):
    tool = EvidenceQueryTool(EvidenceIndex.load(tmp_path))
    empty = tool(text="checkout restarting")
    assert empty["runs"] == [] and empty["run_count"] == 0 and empty["note"] == NOTE
    root = tmp_path / "runs"
    _write_run(root, RUN_A, [_paths_answer(["Pod"], ["shop/checkout"])])
    tool = EvidenceQueryTool(EvidenceIndex.load(root))
    assert tool(text="zzzzqqqq")["runs"] == []
    for bad in ("", "   ", "x" * 201, 42):
        with pytest.raises(EvidenceError):
            tool(text=bad)
    with pytest.raises(EvidenceError):
        tool(record="Pod:shop/checkout", text="checkout")
    # Key-based behaviour is unchanged alongside the new argument.
    assert tool(record="Pod:shop/checkout")["run_count"] == 1


def test_malformed_bundle_manifest_filenames_and_deep_json_do_not_abort_evidence_load(
    tmp_path,
):
    _write_run(
        tmp_path,
        RUN_A,
        [_paths_answer(["Pod"], ["shop/checkout"], summary="validpathsummaryterm")],
    )
    _write_bundle(
        tmp_path, RUN_A, "f" * 32,
        "## Proposed change and verification\n\nmalformedbundleproposalterm",
    )
    manifest_path = tmp_path / RUN_A / "handoff" / ("f" * 32) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"].append({"name": "bad\x00name", "sha256": "0" * 64})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # Deeply nested JSON in an ineligible handoff subdirectory and in another
    # scope directory must also be skipped cleanly without RecursionError.
    deep_json = "[" * 12000 + "]" * 12000
    ignored_dir = tmp_path / RUN_A / "handoff" / "not-a-bundle"
    ignored_dir.mkdir(parents=True)
    (ignored_dir / "manifest.json").write_text(deep_json, encoding="utf-8")
    deep_scope_dir = tmp_path / RUN_A / "handoff" / ("e" * 32)
    deep_scope_dir.mkdir(parents=True)
    (deep_scope_dir / "manifest.json").write_text(deep_json, encoding="utf-8")
    with pytest.raises(ValueError):
        verify_bundle(deep_scope_dir)

    index = EvidenceIndex.load(tmp_path)
    assert len(index.paths) == 1
    assert index.briefs == []
    tool = EvidenceQueryTool(index)
    assert tool(record="Pod:shop/checkout")["run_count"] == 1
    assert tool(text="validpathsummaryterm")["run_count"] == 1
    assert tool(text="malformedbundleproposalterm")["runs"] == []


def test_public_verify_bundle_and_evidence_index_accept_writer_brief_over_64kib(
    tmp_path,
):
    import yaml
    from karto.handoff_bundle import BRIEF_VIEW_MAX

    evidence_dir = tmp_path / "evidence"
    cfg_data = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    cfg_data["mappings"] = str(ROOT / "mappings")
    cfg_data["evidence_root"] = str(evidence_dir)
    cfg_data["repository"] = "demo/shop"
    cfg_path = tmp_path / "proxy.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")

    runtime = build_runtime(cfg_path, evidence_root=evidence_dir)
    long_question = "Why does checkout keep restarting? " * 2200

    async def scenario():
        async with Client(runtime.proxy) as client:
            await client.call_tool(
                "github_pull_request_read",
                {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42},
            )
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            await client.call_tool("kubernetes_pods_list", {})
            await client.call_tool(
                "graph_path",
                {"start": "PullRequest:42", "end_type": "Pod", "question": long_question},
            )
            await client.call_tool("fix_scope", {})
            return (
                await client.call_tool(
                    "handoff_bundle",
                    {"proposal": "Revert commit and verify the large-brief proposal term largebriefproposalok."},
                )
            ).structured_content

    try:
        result = asyncio.run(scenario())
    finally:
        runtime.close()

    bundle = Path(result["bundle_dir"])
    assert (bundle / "brief.md").stat().st_size > BRIEF_VIEW_MAX
    manifest, path_name, path_bytes, digest = verify_bundle(bundle)
    assert manifest["scope_id"] == result["scope_id"]
    assert path_name and path_bytes and digest

    index = EvidenceIndex.load(evidence_dir)
    assert len(index.briefs) == 1
    answer = EvidenceQueryTool(index)(text="largebriefproposalok")
    assert answer["run_count"] == 1
    assert answer["runs"][0]["matches"][0]["kind"] == "fix_brief"
    assert "largebriefproposalok" in answer["runs"][0]["matches"][0]["snippet"]


def test_text_query_redacts_full_prose_before_truncating_at_cap_boundary(tmp_path):
    from karto.redact import redact_text, register_secret

    secret = "ordinary-api-password-12345"
    register_secret(secret)
    prefix = secret[:10]
    base = "checkout " + ("ghp_" + "z" * 3800 + " ") * 2
    prose = base + " " * (7990 - len(base)) + secret
    assert len(prose) == 8017
    assert prefix not in redact_text(prose)

    _write_run(
        tmp_path,
        RUN_A,
        [_paths_answer(["Pod"], ["shop/checkout"], summary=prose)],
    )
    _write_bundle(
        tmp_path,
        RUN_A,
        "f" * 32,
        "## Proposed change and verification\n\n" + prose,
    )
    tool = EvidenceQueryTool(EvidenceIndex.load(tmp_path))
    assert tool(text=prefix)["runs"] == []
    by_checkout = tool(text="checkout")
    assert by_checkout["run_count"] == 1
    for match in by_checkout["runs"][0]["matches"]:
        assert prefix not in match["snippet"]
        assert secret not in match["snippet"]


def test_a_long_run_keeps_its_newest_answers(tmp_path):
    """Past the answer cap, the oldest answers are the ones left out: the
    latest paths of a long run are the ones worth recalling."""
    from karto.evidence import MAX_ANSWERS

    answers = [_paths_answer(["Pod"], [f"pod-{i}"]) for i in range(MAX_ANSWERS + 1)]
    _write_run(tmp_path, RUN_A, answers)
    index = EvidenceIndex.load(tmp_path)
    keys = {path.keys[0] for path in index.paths}
    assert f"pod-{MAX_ANSWERS}" in keys and "pod-0" not in keys
    assert not any("corrupt" in note for note in index.notes)
