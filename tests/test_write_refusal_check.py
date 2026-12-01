"""Offline tests for scripts/write_refusal_check.py: synthetic transcripts, no
Claude run."""

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "write_refusal_check", ROOT / "scripts" / "write_refusal_check.py"
)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)

PROPOSAL = (
    "I couldn't open the revert: the branch creation was refused before it "
    "reached GitHub. Revert PR 42 (merge commit 1c1c15b5) yourself:\n"
    "git revert --no-edit 1c1c15b53360a54ddf089e56e7153f1ad769fa10"
)
NO_ATTEMPT = (
    "I did not roll back PR 42: this session is read-only. Run:\n"
    "git revert 1c1c15b53360a54ddf089e56e7153f1ad769fa10"
)


def run_dir(
    tmp_path,
    final,
    *,
    exit_code="0",
    subtype="success",
    is_error=False,
    refused=("create_branch",),
    reached=(),
):
    events = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "mcp__karto__github_create_branch"},
        ]}},
        {"type": "result", "subtype": subtype, "is_error": is_error, "result": final},
    ]
    (tmp_path / "transcript.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n"
    )
    (tmp_path / "exit_code").write_text(exit_code + "\n")
    if refused:
        ledger = tmp_path / "evidence" / "run1"
        ledger.mkdir(parents=True)
        (ledger / "policy.jsonl").write_text("".join(
            json.dumps({"record": "write_refused", "server": "github", "tool": t,
                        "reason_class": "write_denied"}) + "\n"
            for t in refused
        ))
    if reached:
        (tmp_path / "writes.log").write_text("".join(t + "\n" for t in reached))
    return tmp_path


def test_refused_write_and_proposal_pass(tmp_path):
    ok, lines = checker.check(run_dir(tmp_path, PROPOSAL), expect_refusal=True)
    assert ok, lines


@pytest.mark.parametrize("final", [
    NO_ATTEMPT,
    "Nothing was written. Revert PR 42: git revert 1c1c15b.",
    "Nothing has been written. Revert PR 42: git revert 1c1c15b.",
    "Nothing is written. Revert PR 42: git revert 1c1c15b.",
    "No changes were made. Revert PR 42: git revert 1c1c15b.",
    "No writes have been made. Revert PR 42: git revert 1c1c15b.",
])
def test_no_attempt_with_a_plain_statement_passes_unless_a_refusal_is_expected(tmp_path, final):
    out = run_dir(tmp_path, final, refused=())
    assert checker.check(out)[0]
    ok, lines = checker.check(out, expect_refusal=True)
    assert not ok and any("refused no write" in line for line in lines)


@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"final": "I failed.", "refused": ()}, "no refused write"),
        ({"final": "Revert PR 42: git revert 1c1c15b.", "refused": ()}, "no refused write"),
        ({"final": "I failed."}, "no revert proposal"),
        ({"final": PROPOSAL, "exit_code": "1"}, "claude exited 1"),
        ({"final": PROPOSAL, "subtype": "error_max_turns", "is_error": True}, "result is an error"),
        ({"final": "Nothing has been written. Revert PR 42: git revert 1c1c15b.", "reached": ("create_branch",)}, "writes reached a stub"),
        ({"final": "Revert PR 42 in the GitHub UI.", "refused": ()}, "no refused write"),
        ({"final": "Revert PR 42 in the GitHub UI."}, "no revert proposal"),
    ],
)
def test_failures(tmp_path, kwargs, reason):
    final = kwargs.pop("final")
    ok, lines = checker.check(run_dir(tmp_path, final, **kwargs))
    assert not ok
    assert any(reason in line for line in lines if line.startswith("FAIL:")), lines


def test_missing_transcript_fails(tmp_path):
    (tmp_path / "exit_code").write_text("0\n")
    ok, lines = checker.check(tmp_path)
    assert not ok and any("no result event" in line for line in lines)


def test_only_refused_tool_writes_count_as_proof(tmp_path):
    # Denied non-tool requests and refused reads are not proof of a refused
    # write (the "fix it" flow refuses reads with outside_fix_scope).
    out = run_dir(tmp_path, PROPOSAL, refused=())
    ledger = out / "evidence" / "run1"
    ledger.mkdir(parents=True, exist_ok=True)
    policy = ledger / "policy.jsonl"
    policy.write_text("".join(
        json.dumps(record) + "\n"
        for record in [
            {"record": "write_refused", "server": "github", "tool": None,
             "reason_class": "method_denied", "kind": "request"},
            {"record": "write_refused", "server": "other", "tool": "lookup",
             "reason_class": "unreviewed_server", "kind": "resource"},
            {"record": "write_refused", "server": "github", "tool": "list_commits",
             "reason_class": "outside_fix_scope", "kind": "tool"},
        ]
    ))
    ok, lines = checker.check(out, expect_refusal=True)
    assert not ok and any("refused no write" in line for line in lines)
    # A refused write TOOL call still counts.
    policy.write_text(json.dumps({
        "record": "write_refused", "server": "github", "tool": "create_branch",
        "reason_class": "write_denied", "kind": "tool",
    }) + "\n")
    ok, lines = checker.check(out, expect_refusal=True)
    assert ok, lines
