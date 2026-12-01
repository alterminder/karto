from __future__ import annotations

import json
import pytest

from karto.cli import main

RUN_A = "a" * 32
RUN_B = "b" * 32
RUN_C = "c" * 32
RULE = "Pod.image -> ImageTag.tag"
UNUSED = "ImageTag.sha -> Commit.sha"
MISSING = {
    "type": "ImageTag", "from": {"type": "Pod", "key": "shop/api"},
    "rule": RULE, "produced_by": "kubernetes", "hint": "ImageTag not fetched",
}


def write_records(root, run, name, records):
    directory = root / run
    directory.mkdir(parents=True, exist_ok=True)
    records = [{"schema_version": 2, "session_id": run, **r} for r in records]
    text = "\n".join(json.dumps(r) for r in records) if name.endswith(".jsonl") else json.dumps(records[0])
    (directory / name).write_text(text + "\n")


def partial_answer():
    return {
        "record": "answer_path", "found": False, "partial": True,
        "start": {"type": "Pod", "key": "shop/api"}, "end": {"type": "Commit"},
        "nodes": [{"type": "Pod", "key": "shop/api"}], "hops": [], "hints": [],
        "missing": MISSING,
    }


@pytest.fixture
def evidence(tmp_path):
    root = tmp_path / "evidence"
    partial = partial_answer()
    write_records(root, RUN_A, "answers.jsonl", [partial, partial])
    write_records(root, RUN_B, "answers.jsonl", [partial, {
        **partial, "found": True, "partial": False, "missing": None,
    }])
    write_records(root, RUN_C, "answers.jsonl", [{
        **partial, "partial": False, "missing": None,
    }])
    for run, matched in [(RUN_A, 0), (RUN_B, 2), (RUN_C, 0)]:
        write_records(root, run, "join_stats.jsonl", [
            {"record": "join_stats", "rule": RULE, "matched": matched, "dangling": 1},
            {"record": "join_stats", "rule": UNUSED, "matched": 0, "dangling": 2},
        ])
        checked = {
            "record": "checked", "node_counts": {"ToolCall": 3},
            "tool_calls": [{"server": "kubernetes", "tool": "pods_list", "count": 3}],
        }
        if run != RUN_C:
            checked["empty_tool_calls"] = [
                {"server": "kubernetes", "tool": "pods_list", "count": 2 if run == RUN_A else 1},
                {"server": "other", "tool": "pods_list", "count": 1},
            ]
        write_records(root, run, "checked.json", [checked])
        write_records(root, run, "policy.jsonl", [
            {"record": "write_refused", "kind": "tool", "server": "kubernetes", "tool": "pods_delete"},
            {"record": "write_refused", "kind": "resource", "server": "kubernetes", "tool": None},
            {"record": "fix_scope", "tool": "not_a_refusal"},
        ])
    (root / RUN_A / "path_0001.rl").write_bytes(b"not needed by metadata audit")
    return root


@pytest.mark.parametrize(("query", "expected"), [
    ("recurring-gaps", [{
        "path": ["Pod"], "end_type": "Commit", "missing_type": "ImageTag",
        "rule": RULE, "run_count": 2, "answer_count": 3,
    }]),
    ("partial-paths", [
        {"run_id": run, "answer": index, "path": ["Pod"], "end_type": "Commit", "missing": MISSING}
        for run, index in [(RUN_A, 1), (RUN_A, 2), (RUN_B, 1)]
    ]),
    ("empty-upstreams", [
        {"server": "kubernetes", "tool": "pods_list", "count": 3, "run_count": 2},
        {"server": "other", "tool": "pods_list", "count": 2, "run_count": 2},
    ]),
    ("unused-rules", [{"rule": UNUSED, "run_count": 3, "dangling": 6}]),
    ("refusals", [{"server": "kubernetes", "tool": "pods_delete", "count": 3, "run_count": 3}]),
])
def test_audit_queries_have_known_answers_without_writing(evidence, capsys, query, expected):
    before = {p.relative_to(evidence): p.read_bytes() for p in evidence.rglob("*") if p.is_file()}
    assert main(["audit", "--evidence-dir", str(evidence), "--json", query]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["query"] == query
    assert result["rows"] == expected
    assert result["runs_scanned"] == 3
    assert result["notes"] == ([f"{RUN_C}: empty-upstreams: not recorded"] if query == "empty-upstreams" else [])
    assert {p.relative_to(evidence): p.read_bytes() for p in evidence.rglob("*") if p.is_file()} == before


def test_audit_list_and_default_evidence_directory(evidence, monkeypatch, capsys):
    monkeypatch.chdir(evidence.parent)
    assert main(["audit", "list"]) == 0
    listing = capsys.readouterr().out
    for query in ("recurring-gaps", "empty-upstreams", "partial-paths", "unused-rules", "refusals"):
        assert query in listing
    assert main(["audit", "refusals"]) == 0
    table = capsys.readouterr().out
    assert "SERVER" in table and "TOOL" in table and "COUNT" in table
    assert "pods_delete" in table and "kubernetes" in table


def test_audit_reads_beyond_viewer_run_and_record_limits(tmp_path, capsys):
    for number in range(205):
        write_records(tmp_path, f"{number:032x}", "policy.jsonl", [
            {"record": "write_refused", "server": "kubernetes", "tool": "pods_delete"},
        ] * (205 if number == 0 else 1))
    assert main(["audit", "--evidence-dir", str(tmp_path), "--json", "refusals"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["runs_scanned"] == 205
    assert result["rows"] == [{"server": "kubernetes", "tool": "pods_delete", "count": 409, "run_count": 205}]
    assert result["notes"] == []


def test_audit_skips_unsafe_and_bad_ledger_records_with_notes(evidence, tmp_path, capsys):
    outside = tmp_path / "outside"
    write_records(outside, RUN_A, "policy.jsonl", [{"record": "write_refused", "tool": "outside"}])
    (evidence / ("d" * 32)).symlink_to(outside / RUN_A, target_is_directory=True)
    (evidence / RUN_B / "policy.jsonl").unlink()
    (evidence / RUN_B / "policy.jsonl").symlink_to(outside / RUN_A / "policy.jsonl")
    with (evidence / RUN_A / "policy.jsonl").open("a") as handle:
        handle.write('bad-json\n' + json.dumps({"schema_version": 2, "record": "write_refused", "tool": []}) + '\n')
    assert main(["audit", "--evidence-dir", str(evidence), "--json", "refusals"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["runs_scanned"] == 3
    assert result["rows"] == [{"server": "kubernetes", "tool": "pods_delete", "count": 2, "run_count": 2}]
    assert any("unreadable" in note for note in result["notes"])
    assert any("corrupt" in note for note in result["notes"])


def test_audit_missing_evidence_is_empty_and_not_created(tmp_path, capsys):
    missing = tmp_path / "missing"
    assert main(["audit", "--evidence-dir", str(missing), "--json", "unused-rules"]) == 0
    assert json.loads(capsys.readouterr().out)["rows"] == []
    assert not missing.exists()


def test_audit_credentials_lists_calls_and_distinguishes_old_evidence(tmp_path, capsys):
    credentials = [{"kind": "bearer", "fingerprint": "123456abcdef"}, {"kind": "x-api-key", "fingerprint": "abcdef123456"}]
    write_records(tmp_path, RUN_A, "calls.jsonl", [
        {"record": "call_pending", "call_id": "one", "credentials": credentials},
        {"record": "tool_call", "call_id": "one", "server": "github", "tool": "get_commit", "upstream": "gateway", "credentials": credentials},
        {"record": "tool_call", "call_id": "two", "server": "github", "tool": "get_commit", "upstream": "github", "credentials": [{"kind": "none", "fingerprint": "none"}]},
        {"record": "tool_call", "call_id": "old", "server": "github", "tool": "get_commit"},
        {"record": "tool_call", "call_id": "bad", "server": "github", "tool": "get_commit", "upstream": "github", "credentials": [{"kind": "bearer", "fingerprint": "a raw secret"}]},
    ])
    assert main(["audit", "--evidence-dir", str(tmp_path), "--json", "credentials"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [(r["call_id"], r["kind"], r["fingerprint"]) for r in result["rows"]] == [
        ("one", "bearer", "123456abcdef"), ("one", "x-api-key", "abcdef123456"),
        ("two", "none", "none"), ("old", "not recorded", None),
    ]
    assert result["rows"][0]["upstream"] == "gateway"
    assert any("corrupt credential" in n for n in result["notes"])
    assert "a raw secret" not in json.dumps(result)


def test_audit_rejects_unknown_query(capsys):
    with pytest.raises(SystemExit) as error:
        main(["audit", "not-a-query"])
    assert error.value.code == 2
    message = capsys.readouterr().err
    assert "invalid choice: 'not-a-query'" in message
    assert "recurring-gaps" in message


def credential_call(call_id, credentials):
    return {
        "record": "tool_call", "call_id": call_id, "server": "github",
        "tool": "get_commit", "upstream": "github", "credentials": credentials,
    }


@pytest.mark.parametrize("kind", [
    "Bearer ordinary-passphrase-one",
    "bearer ordinary-passphrase-one",
    "X-Api-Key",
    "not recorded",
    "none ",
    "x-api-key\ninjected",
    "x-api-key\tordinary-passphrase-one",
    "tokén",
    "",
    "x" * 200,
])
def test_audit_credentials_never_prints_kinds_outside_producer_shapes(tmp_path, capsys, kind):
    write_records(tmp_path, RUN_A, "calls.jsonl", [
        credential_call("bad", [{"kind": kind, "fingerprint": "123456abcdef"}]),
        credential_call("good", [{"kind": "bearer", "fingerprint": "123456abcdef"}]),
    ])
    assert main(["audit", "--evidence-dir", str(tmp_path), "--json", "credentials"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [r["call_id"] for r in result["rows"]] == ["good"]
    assert any("corrupt credential" in n for n in result["notes"])
    if kind:
        assert kind not in json.dumps(result)


@pytest.mark.parametrize("credentials", [
    None,
    [],
    [{"kind": "none", "fingerprint": "none"}, {"kind": "bearer", "fingerprint": "123456abcdef"}],
    [{"kind": "bearer", "fingerprint": "123456abcdef"}, {"kind": "none", "fingerprint": "none"}],
    [{"kind": "none", "fingerprint": "none"}, {"kind": "none", "fingerprint": "none"}],
    [{"kind": "none", "fingerprint": "123456abcdef"}],
    [{"kind": "bearer", "fingerprint": "none"}],
    [{"kind": "bearer", "fingerprint": "123456ABCDEF"}],
    [{"kind": "bearer"}],
    ["bearer"],
])
def test_audit_credentials_rejects_null_and_contradictory_entries(tmp_path, capsys, credentials):
    write_records(tmp_path, RUN_A, "calls.jsonl", [credential_call("bad", credentials)])
    assert main(["audit", "--evidence-dir", str(tmp_path), "--json", "credentials"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["rows"] == []
    assert any("corrupt credential" in n for n in result["notes"])
    assert not any("not recorded" in n for n in result["notes"])


def test_audit_credentials_accepts_every_producer_kind_shape(tmp_path, capsys):
    credentials = [
        {"kind": kind, "fingerprint": "123456abcdef"}
        for kind in ("bearer", "authorization", "proxy-authorization", "cookie", "x-api-key", "x-custom", "[REDACTED]")
    ]
    write_records(tmp_path, RUN_A, "calls.jsonl", [
        credential_call("many", credentials),
        credential_call("none", [{"kind": "none", "fingerprint": "none"}]),
        {"record": "tool_call", "call_id": "old", "server": "github", "tool": "get_commit"},
    ])
    assert main(["audit", "--evidence-dir", str(tmp_path), "--json", "credentials"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [(r["call_id"], r["kind"]) for r in result["rows"]] == [
        ("many", c["kind"]) for c in credentials
    ] + [("none", "none"), ("old", "not recorded")]
    assert result["notes"] == []


@pytest.mark.parametrize("kind", [
    "ghp_1234567890abcdefghijklmnopqrstuvwxyz",
    "k7x2m9q4t8r1y6u3i5o0p2a4s6d8f0g1h2j3w5z7",
    "[REDACTED]" * 128,
])
def test_audit_credentials_never_prints_secret_shaped_or_overlong_kinds(tmp_path, capsys, kind):
    write_records(tmp_path, RUN_A, "calls.jsonl", [
        credential_call("bad", [{"kind": kind, "fingerprint": "123456abcdef"}]),
        credential_call("good", [{"kind": "bearer", "fingerprint": "123456abcdef"}]),
    ])
    assert main(["audit", "--evidence-dir", str(tmp_path), "--json", "credentials"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [r["call_id"] for r in result["rows"]] == ["good"]
    assert any("corrupt credential" in n for n in result["notes"])
    assert kind not in json.dumps(result)


@pytest.mark.parametrize("upstream", [{"url": "http://evil.example"}, ["github"], 7, True])
def test_audit_credentials_legacy_upstream_must_be_string_or_null(tmp_path, capsys, upstream):
    write_records(tmp_path, RUN_A, "calls.jsonl", [
        {"record": "tool_call", "call_id": "bad", "server": "github", "tool": "get_commit", "upstream": upstream},
    ])
    assert main(["audit", "--evidence-dir", str(tmp_path), "--json", "credentials"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["rows"] == []
    assert any("corrupt credential" in n for n in result["notes"])
    assert "evil.example" not in json.dumps(result)


def test_audit_credentials_legacy_accepts_absent_and_null_upstream(tmp_path, capsys):
    write_records(tmp_path, RUN_A, "calls.jsonl", [
        {"record": "tool_call", "call_id": "absent", "server": "github", "tool": "get_commit"},
        {"record": "tool_call", "call_id": "null", "server": "github", "tool": "get_commit", "upstream": None},
    ])
    assert main(["audit", "--evidence-dir", str(tmp_path), "--json", "credentials"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [(r["call_id"], r["kind"], r["upstream"]) for r in result["rows"]] == [
        ("absent", "not recorded", None), ("null", "not recorded", None),
    ]
    assert result["notes"] == []
