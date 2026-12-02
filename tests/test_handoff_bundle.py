"""The handoff bundle (``handoff_bundle``): one directory per frozen fix
scope, its redacted bounded brief, its verified path copy, the read-only MCP
config and the manifest digests — plus the viewer's copy-only bundle panel
and the shell-quoted ``handoff.targets`` command lines."""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from karto.action_targets import ACTION_TARGETS_NOTE
from karto.config import build_runtime
from karto.handoff import mcp_config
from karto.handoff_bundle import (
    BUNDLE_REFUSALS,
    DIGEST_MISMATCH,
    NO_SCOPE,
    PATH_MISSING,
    PROPOSAL_MAX,
    PROPOSAL_TOO_LONG,
    build_bundle,
    bundle_info,
    render_target,
)
from karto.viewer import ViewerServer

ROOT = Path(__file__).resolve().parents[1]
SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
RULE_UID = "checkout-high-5xx"
ALERT = "CheckoutHigh5xx/shop/checkout-7f9c"
QUESTION = "Why is checkout failing?"
PROPOSAL = (
    "Revert the merge commit and verify the alert clears:\n"
    f"git revert --no-edit {SHA}\n"
    "Then check the pod runs the previous image. Nothing was written."
)
TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"

# The investigation that produces the incident answer path
# (Alert -> Pod -> ImageTag -> Commit -> PullRequest).
INCIDENT_CALLS = [
    ("github_pull_request_read", {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42}),
    ("github_list_commits", {"owner": "demo", "repo": "shop"}),
    ("kubernetes_pods_list", {}),
    ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": RULE_UID}),
]
PATH_ARGS = {"start": f"Alert:{ALERT}", "end_type": "PullRequest", "question": QUESTION}


def _config(tmp_path, *, repository="demo/shop", targets=None, handoff=None):
    data = yaml.safe_load((ROOT / "proxy.yaml").read_text())
    data["mappings"] = str(ROOT / "mappings")
    data["evidence_root"] = str(tmp_path / "evidence")
    if repository is not None:
        data["repository"] = repository
    if handoff is not None:
        data["handoff"] = handoff
    elif targets is not None:
        data["handoff"] = {"targets": targets}
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def _run(runtime, fn):
    async def scenario():
        async with Client(runtime.proxy) as client:
            return await fn(client)

    return asyncio.run(scenario())


async def _investigate(client):
    for name, args in INCIDENT_CALLS:
        await client.call_tool(name, args)
    return (await client.call_tool("graph_path", PATH_ARGS)).structured_content


def _frozen(tmp_path, *, ttl=None, **kwargs):
    """A runtime with the found answer path and a frozen fix scope."""
    runtime = build_runtime(_config(tmp_path, **kwargs), evidence_root=tmp_path / "evidence")
    if ttl is not None:
        runtime.fix_scope.ttl = ttl
    try:

        async def scenario(client):
            answer = await _investigate(client)
            assert answer["found"] is True
            return (await client.call_tool("fix_scope", {})).structured_content

        scope = _run(runtime, scenario)
    except Exception:
        runtime.close()
        raise
    return runtime, scope


def _bundle(runtime, scope, proposal=PROPOSAL):
    def call(client):
        return client.call_tool("handoff_bundle", {"proposal": proposal})

    return _run(runtime, call).structured_content


def _request(port: int, method: str, path: str, body: bytes | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, body=body)
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


# -- bundle contents ---------------------------------------------------------


def test_bundle_contents_and_manifest(tmp_path):
    runtime, scope = _frozen(tmp_path)
    try:
        result = _bundle(runtime, scope)
    finally:
        runtime.close()
    bundle = Path(runtime.ledger.directory) / "handoff" / scope["scope_id"]
    assert result["bundle_dir"] == str(bundle)
    assert result["scope_id"] == scope["scope_id"] and result["run_id"] == runtime.run_id

    # brief.md: question, linked path summary ("linked, not caused"), the
    # evidence digest, the scope ID and the proposed change with its steps.
    brief = (bundle / "brief.md").read_text()
    assert QUESTION in brief
    assert "linked, not caused" in brief
    assert scope["path_sha256"] in brief
    assert scope["scope_id"] in brief
    assert PROPOSAL in brief
    assert "- Alert: " + ALERT in brief and "- PullRequest: demo/shop#42" in brief

    # The path copy is byte-identical to the digest-checked file.
    copy = bundle / scope["path_file"]
    assert hashlib.sha256(copy.read_bytes()).hexdigest() == scope["path_sha256"]

    # mcp.json is the one gated read-only Relate config, pointed at the copy.
    answers = Path(runtime.ledger.directory) / "answers.jsonl"
    assert json.loads((bundle / "mcp.json").read_text()) == mcp_config(
        answers.resolve(), copy.resolve()
    )

    # manifest.json holds the SHA-256 of every file in the bundle.
    manifest = json.loads((bundle / "manifest.json").read_text())
    names = {entry["name"] for entry in manifest["files"]}
    assert names == {"brief.md", scope["path_file"], "mcp.json"}
    for entry in manifest["files"]:
        assert entry["sha256"] == hashlib.sha256((bundle / entry["name"]).read_bytes()).hexdigest()
    assert manifest["scope_id"] == scope["scope_id"]


def test_bundle_manifest_carries_approved_paths(tmp_path):
    from karto.handoff_bundle import verify_bundle

    runtime, scope = _frozen(tmp_path)
    try:
        _bundle(runtime, scope)
    finally:
        runtime.close()
    bundle = Path(runtime.ledger.directory) / "handoff" / scope["scope_id"]
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert isinstance(manifest["approved_paths"], list)
    assert all(isinstance(p, str) and p for p in manifest["approved_paths"])
    verify_bundle(bundle)  # the additive field verifies cleanly
    # A malformed approved_paths is refused by the verifier.
    manifest["approved_paths"] = "src/app.py"
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="approved_paths"):
        verify_bundle(bundle)


def test_bundle_manifest_and_brief_carry_action_targets(tmp_path):
    """A Pod + Application path: the same target list lands in manifest.json
    (for a later issuer, no prose parsing) and as a short brief section."""
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:
        graph = runtime.graph
        graph.upsert_node(
            "Pod", "shop/checkout-7f9c",
            {"name": "checkout-7f9c", "namespace": "shop", "owner_kind": "ReplicaSet",
             "owner_name": "checkout-7f9c", "template_hash": "7f9c"},
        )
        graph.upsert_node("Application", "argocd/checkout", {"name": "checkout", "namespace": "argocd"})
        graph.upsert_node("PullRequest", "demo/shop#42", {"number": 42, "repo": "demo/shop"})
        graph.upsert_edge("PullRequest", "demo/shop#42", "Pod", "shop/checkout-7f9c", "LINKS", "c1")
        graph.upsert_edge("Pod", "shop/checkout-7f9c", "Application", "argocd/checkout", "LINKS", "c1")
        runtime.ledger.record_answer(
            graph,
            {
                "found": True,
                "nodes": [
                    {"type": "PullRequest", "key": "demo/shop#42"},
                    {"type": "Pod", "key": "shop/checkout-7f9c"},
                    {"type": "Application", "key": "argocd/checkout"},
                ],
                "edges": [
                    {"type": "LINKS", "from": {"type": "PullRequest", "key": "demo/shop#42"},
                     "to": {"type": "Pod", "key": "shop/checkout-7f9c"}, "call_ids": ["c1"], "calls": []},
                    {"type": "LINKS", "from": {"type": "Pod", "key": "shop/checkout-7f9c"},
                     "to": {"type": "Application", "key": "argocd/checkout"}, "call_ids": ["c1"], "calls": []},
                ],
                "time_order": {"nodes": [], "pairs": []},
                "truncated": False, "summary": "linked", "hints": [],
            },
            start={"type": "PullRequest", "key": "demo/shop#42"},
            end={"type": "Application", "key": "argocd/checkout"},
            question=QUESTION,
        )
        runtime.fix_scope.freeze()
        scope = runtime.fix_scope.active()
        result = build_bundle(scope, runtime.ledger, PROPOSAL)
    finally:
        runtime.close()
    bundle = Path(result["bundle_dir"])
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["action_targets"] == scope.action_targets
    assert {"Deployment", "Application", "PullRequest"} <= {
        t["kind"] for t in manifest["action_targets"]
    }
    # The file set and digests are unchanged by the additive manifest field.
    assert {e["name"] for e in manifest["files"]} == {"brief.md", scope.path_file, "mcp.json"}
    for entry in manifest["files"]:
        assert entry["sha256"] == hashlib.sha256((bundle / entry["name"]).read_bytes()).hexdigest()
    brief = (bundle / "brief.md").read_text()
    assert "## Action targets" in brief
    assert ACTION_TARGETS_NOTE in brief
    assert "Deployment shop/checkout" in brief


def test_a_rebuilt_bundle_stays_one_directory_per_scope(tmp_path):
    runtime, scope = _frozen(tmp_path)
    try:
        first = _bundle(runtime, scope)
        second = _bundle(runtime, scope, proposal="A different proposal.")
    finally:
        runtime.close()
    assert second["bundle_dir"] == first["bundle_dir"]
    bundles = list((Path(runtime.ledger.directory) / "handoff").iterdir())
    assert [b.name for b in bundles] == [scope["scope_id"]]
    assert "A different proposal." in (Path(second["bundle_dir"]) / "brief.md").read_text()


def test_a_rebuilt_bundle_keeps_its_mirrored_action_checks(tmp_path):
    from karto.handoff_bundle import append_action_check

    runtime, scope = _frozen(tmp_path)
    try:
        first = _bundle(runtime, scope)
        data = b'{"overall": "passed"}'
        record = {"record": "action_check", "check_file": "action_check_0001.json",
                  "check_sha256": hashlib.sha256(data).hexdigest()}
        assert append_action_check(runtime.ledger.directory, scope["scope_id"],
                                   "action_check_0001.json", data, record)
        second = _bundle(runtime, scope, proposal="A revised proposal.")
    finally:
        runtime.close()
    bundle = Path(second["bundle_dir"])
    assert bundle == Path(first["bundle_dir"])
    assert (bundle / "action_check_0001.json").read_bytes() == data
    assert json.loads((bundle / "action_checks.jsonl").read_text()) == record


def test_a_tampered_path_file_refuses_the_bundle(tmp_path):
    runtime, scope = _frozen(tmp_path)
    try:
        path_file = Path(runtime.ledger.directory) / scope["path_file"]
        original = path_file.read_bytes()
        path_file.write_bytes(original + b"x")
        with pytest.raises(ToolError) as error:
            _bundle(runtime, scope)
        path_file.unlink()
        with pytest.raises(ToolError) as missing:
            _bundle(runtime, scope)
    finally:
        runtime.close()
    assert str(error.value) == BUNDLE_REFUSALS[DIGEST_MISMATCH]
    assert str(missing.value) == BUNDLE_REFUSALS[PATH_MISSING]
    assert not (Path(runtime.ledger.directory) / "handoff").exists()


# -- the proposal is data: redacted and bounded ------------------------------


def test_the_proposal_is_redacted_in_the_brief(tmp_path):
    runtime, scope = _frozen(tmp_path)
    try:
        _bundle(runtime, scope, proposal=f"{PROPOSAL}\ntoken: {TOKEN}")
    finally:
        runtime.close()
    brief = (Path(runtime.ledger.directory) / "handoff" / scope["scope_id"] / "brief.md").read_text()
    assert TOKEN not in brief
    assert "[REDACTED]" in brief
    assert "git revert --no-edit" in brief


def test_brief_preserves_drill_operational_strings_and_redacts_secrets(tmp_path):
    runtime, scope = _frozen(tmp_path)
    unminted_hex = "4f8a2c6e1b9d0375a2e4c8f1b6d90375"
    slash_secret = "aB3/dE6fG9/hI2jK5lM8nO1pQ4rS7tU0vW3xY6z="
    aws_key = "AKIAIOSFODNN7EXAMPLE"
    jwt_token = (
        "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9"
        ".eyJzdWIiOiJmaXhlciIsImV4cCI6OTk5OTk5OTk5OX0"
        ".sig1234567890abcdef"
    )
    proposal = "\n".join([
        "pod cgroup container_memory_max_usage_bytes jumped from 33.29 MiB to 142.74 MiB",
        f"- Scope ID: {scope['scope_id']} (generation 1, run_id {runtime.run_id})",
        "PR #311 only touched infrastructure/mcp-context-graph/* and should not be reverted.",
        "git add applications/mcgp-demo/deployment.yaml",
        f"leaks: {unminted_hex} {slash_secret} {aws_key} {TOKEN} {jwt_token}",
    ])
    try:
        _bundle(runtime, scope, proposal=proposal)
    finally:
        runtime.close()
    brief = (Path(runtime.ledger.directory) / "handoff" / scope["scope_id"] / "brief.md").read_text()
    assert "container_memory_max_usage_bytes" in brief
    assert f"- Scope ID: {scope['scope_id']} (generation 1, run_id {runtime.run_id})" in brief
    assert "infrastructure/mcp-context-graph/*" in brief
    assert "git add applications/mcgp-demo/deployment.yaml" in brief
    for secret in (unminted_hex, slash_secret, aws_key, TOKEN, jwt_token):
        assert secret not in brief
    assert "leaks: [REDACTED] [REDACTED] [REDACTED] [REDACTED] [REDACTED]" in brief


def test_an_over_long_proposal_is_refused_and_nothing_is_written(tmp_path):
    runtime, scope = _frozen(tmp_path)
    try:
        with pytest.raises(ToolError) as error:
            _bundle(runtime, scope, proposal="x" * (PROPOSAL_MAX + 1))
    finally:
        runtime.close()
    assert str(error.value) == BUNDLE_REFUSALS[PROPOSAL_TOO_LONG]
    assert not (Path(runtime.ledger.directory) / "handoff").exists()


# -- no bundle without a live scope ------------------------------------------


def test_no_frozen_scope_refuses_and_writes_no_bundle(tmp_path):
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    try:

        async def scenario(client):
            await _investigate(client)
            try:
                await client.call_tool("handoff_bundle", {})
            except ToolError as error:
                return str(error)
            return None

        message = _run(runtime, scenario)
    finally:
        runtime.close()
    assert message == BUNDLE_REFUSALS[NO_SCOPE]
    assert not (Path(runtime.ledger.directory) / "handoff").exists()


def test_an_expired_scope_is_refused(tmp_path):
    runtime, scope = _frozen(tmp_path, ttl=0.05)
    try:
        time.sleep(0.1)
        with pytest.raises(ToolError) as error:
            _bundle(runtime, scope)
    finally:
        runtime.close()
    assert str(error.value) == BUNDLE_REFUSALS[NO_SCOPE]
    assert not (Path(runtime.ledger.directory) / "handoff").exists()


def test_an_ended_scope_is_refused(tmp_path):
    runtime, scope = _frozen(tmp_path)
    try:
        runtime.fix_scope.end("apply")
        with pytest.raises(ToolError) as error:
            _bundle(runtime, scope)
    finally:
        runtime.close()
    assert str(error.value) == BUNDLE_REFUSALS[NO_SCOPE]
    assert not (Path(runtime.ledger.directory) / "handoff").exists()


# -- target command lines: shown and copied, never executed ------------------


def test_render_target_quotes_arguments(tmp_path):
    template = "submit.sh {repo} from_spec {brief}"
    repo = "demo/shop; rm -rf / #"
    brief = "/tmp/$(touch pwned); 'quoted'.md"
    line = render_target(template, repo, brief)
    # Pasting the line passes each value as one argument: no shell injection.
    assert shlex.split(line) == ["submit.sh", repo, "from_spec", brief]
    assert f"{repo} from_spec" not in line


def test_a_target_template_must_name_repo_and_brief(tmp_path):
    with pytest.raises(ValueError, match="handoff.targets"):
        build_runtime(
            _config(tmp_path, targets=[{"name": "Bot", "command": "run {repo}"}]),
            evidence_root=tmp_path / "evidence",
        )
    runtime = build_runtime(
        _config(
            tmp_path,
            targets=[
                {"name": "Fixer agent", "command": "submit.sh {repo} from_spec {brief}"},
                {"name": "Team bot", "command": "our-fix {brief} {repo}"},
            ],
        ),
        evidence_root=tmp_path / "evidence",
    )
    try:
        assert [t.name for t in runtime.settings.handoff_targets] == ["Fixer agent", "Team bot"]
    finally:
        runtime.close()


# -- the viewer's Hand off panel --------------------------------------------


@pytest.fixture(scope="module")
def served(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("bundle")
    runtime, scope = _frozen(tmp_path)
    _bundle(runtime, scope)
    server = ViewerServer(runtime, port=0)
    server.start()
    try:
        yield server.address[1], runtime, scope
    finally:
        server.stop()
        runtime.close()


def test_api_handoff_carries_the_bundle_with_copy_only_targets(served):
    port, runtime, scope = served
    status, _, body = _request(port, "GET", "/api/handoff")
    assert status == 200
    bundle = json.loads(body)["bundle"]
    directory = Path(runtime.ledger.directory) / "handoff" / scope["scope_id"]
    assert bundle["dir"] == str(directory)
    assert bundle["brief_file"] == "brief.md"
    assert bundle["brief"] == (directory / "brief.md").read_text()
    assert PROPOSAL in bundle["brief"]
    assert bundle["scope_id"] == scope["scope_id"]
    # The fixer line is rendered with shell-quoted arguments, from config.
    brief_path = str(directory / "brief.md")
    assert bundle["targets"] == [
        {"name": "Fixer agent", "command": f"submit.sh demo/shop from_spec {shlex.quote(brief_path)}"}
    ]
    assert shlex.split(bundle["targets"][0]["command"]) == [
        "submit.sh", "demo/shop", "from_spec", brief_path,
    ]
    names = {entry["name"] for entry in bundle["files"]}
    assert names == {"brief.md", scope["path_file"], "mcp.json"}


def test_api_handoff_without_a_bundle_has_no_bundle_key(tmp_path):
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    server = ViewerServer(runtime, port=0)
    server.start()
    try:
        status, _, body = _request(server.address[1], "GET", "/api/handoff")
        assert status == 200 and json.loads(body) == {}
    finally:
        server.stop()
        runtime.close()


# The panel's own bundle rendering, run in Node over a stub DOM: every value
# lands in textContent, and a click copies (never fetches or runs) the text.
_PANEL_HARNESS = r"""
const src = require("fs").readFileSync(0, "utf8");
let nextId = 0;
const els = {};
function makeNode(id) {
  return {
    id, hidden: false, disabled: false, textContent: "", value: "", title: "",
    className: "", attrs: {}, children: [], listeners: {},
    get firstChild() { return this.children.length ? this.children[0] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    addEventListener(k, fn) { (this.listeners[k] = this.listeners[k] || []).push(fn); },
    appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; },
    focus() {}, select() {},
  };
}
const node = (id) => els[id] || (els[id] = makeNode(id));
global.document = { getElementById: node, createElement: () => makeNode("created-" + nextId++) };
global.navigator = {};
let fetches = 0;
global.fetch = () => { fetches += 1; return Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve("") }); };
const panel = new Function(src + "\nreturn renderHandoff;")();
panel(JSON.parse(process.env.HANDOFF_JSON));
const click = (el) => (el.listeners.click || []).forEach((fn) => fn.call(el));
// No clipboard in the stub: copyText falls back to the copy-by-hand box,
// which is where each click's text must land.
const box = node("ho-copybox");
const before = fetches;
click(node("ho-copy-brief"));
const briefCopy = box.value;
click(node("ho-copy-bundle-path"));
const dirCopy = box.value;
const row = node("ho-targets");
row.children.forEach(click);
const commandCopy = box.value;
console.log(JSON.stringify({
  bundleVisible: !node("ho-bundle").hidden,
  briefName: node("ho-brief-name").textContent,
  targetsVisible: !row.hidden,
  sendButtons: row.children.filter((c) => c.id.indexOf("created-") === 0 && c.textContent.indexOf("Send to ") === 0).map((c) => c.textContent),
  copied: [briefCopy, dirCopy, commandCopy],
  fetchesDuringClicks: fetches - before,
}));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")
def test_panel_renders_the_bundle_as_text_and_only_copies(served):
    port, _, _ = served
    _, _, body = _request(port, "GET", "/api/handoff")
    page = (ROOT / "src/karto/viewer_page.html").read_text()
    panel = page[page.index("// -- Hand off panel") : page.index("var lastSnap = null;")]
    # Text-only rendering, on pain of XSS from brief and command strings.
    assert "textContent" in panel
    for unsafe in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe not in panel
    result = subprocess.run(
        ["node", "-e", _PANEL_HARNESS],
        input=panel, capture_output=True, text=True, timeout=30,
        env={**os.environ, "HANDOFF_JSON": body.decode()},
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout)
    bundle = json.loads(body)["bundle"]
    assert seen["bundleVisible"] and seen["briefName"] == "brief.md"
    assert seen["targetsVisible"] and seen["sendButtons"] == ["Send to Fixer agent"]
    # Clicks copy exactly the brief, the bundle path and the command line,
    # and touch neither the network nor anything executable.
    assert seen["copied"] == [bundle["brief"], bundle["dir"], bundle["targets"][0]["command"]]
    assert seen["fetchesDuringClicks"] == 0


def test_bundle_info_is_read_only_and_picks_the_newest_bundle(tmp_path):
    runtime, scope = _frozen(tmp_path)
    try:
        _bundle(runtime, scope)
    finally:
        runtime.close()
    directory = Path(runtime.ledger.directory)
    info = bundle_info(directory, repository="demo/shop", targets=runtime.settings.handoff_targets)
    assert info["dir"] == str(directory / "handoff" / scope["scope_id"])
    assert info["brief"].startswith("# Fix brief")
    assert bundle_info(tmp_path / "nowhere") is None


# -- review fixes: paste-safe templates --------------------------------------
# A rendered command line must change nothing when pasted into a shell: each
# template word is a whole {repo} / {brief} placeholder or a plain word, and
# the shell must receive every value as exactly one argument.


def _printargs(tmp_path) -> Path:
    """A harmless argument printer; runs instead of anything destructive."""
    script = tmp_path / "printargs"
    script.write_text('#!/bin/sh\nprintf \'%s\\0\' "$@"\n')
    script.chmod(0o755)
    return script


def _run_line(tmp_path, line: str) -> list[str]:
    """Run the copied line in a real shell and return the argv it produced."""
    result = subprocess.run(["sh", "-c", line], cwd=tmp_path, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    return [a for a in result.stdout.decode().split("\0") if a != ""]


HOSTILE_TEMPLATES = [
    './printargs "{repo}" from_spec "{brief}"',      # quoted placeholders
    "./printargs '{repo}' from_spec '{brief}'",
    "./printargs pre{repo} from_spec {brief}",       # embedded placeholder
    "./printargs {repo}{brief} from_spec",           # glued placeholders
    "./printargs {repo} from_spec {brief}; echo PWNED",          # separator
    "./printargs {repo} from_spec {brief} $(echo PWNED)",        # substitution
    "./printargs {repo} from_spec {brief} `echo PWNED`",         # backticks
    "./printargs {repo} from_spec {brief}\necho PWNED",          # newline
    "./printargs {repo} from_spec {brief} | ./printargs PWNED",  # pipe
    "./printargs {repo} from_spec {brief} > /dev/null",          # redirect
]

HOSTILE_VALUES = [
    ("demo/shop", "/tmp/brief file.md"),
    ("x{brief}y", "a{repo}b"),  # substituted values must not re-substitute
    ("demo/shop; echo PWNED", "/tmp/$(echo PWNED)/`echo PWNED`/b.md"),
]


def test_quoted_or_metacharacter_templates_are_rejected(tmp_path):
    """Blocker 1: no accepted template may put a placeholder inside quotes,
    embed it in a word, or carry shell metacharacters in its literal text."""
    for template in HOSTILE_TEMPLATES:
        with pytest.raises(ValueError, match="handoff.targets"):
            build_runtime(
                _config(tmp_path, targets=[{"name": "Bot", "command": template}]),
                evidence_root=tmp_path / "evidence",
            )


def test_no_accepted_template_allows_shell_substitution(tmp_path):
    """Blocker 1 regression: run every accepted rendering in a real shell and
    demand the exact argv back — shlex.split alone cannot see expansion."""
    _printargs(tmp_path)
    for template in [*HOSTILE_TEMPLATES, "./printargs {repo} from_spec {brief}"]:
        try:
            line = render_target(template, "demo/shop", "/tmp/brief file.md")
        except ValueError:
            continue  # rejected outright: nothing can be pasted from it
        for repo, brief in HOSTILE_VALUES:
            line = render_target(template, repo, brief)
            assert _run_line(tmp_path, line) == [repo, "from_spec", brief], (
                f"template {template!r} with {repo!r}/{brief!r} expanded in the shell: {line!r}"
            )


# -- review fixes: evidence-root containment ---------------------------------


def _marker(directory: Path) -> set[str]:
    return {entry.name for entry in directory.iterdir()}


def test_symlinked_handoff_directory_is_refused(tmp_path):
    """Blocker 2: replacing <run>/handoff with a symlink must not write or
    remove anything outside the session directory."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "marker.txt").write_text("keep me")
    os.symlink(outside, run_dir / "handoff")
    try:
        with pytest.raises(ToolError) as error:
            _bundle(runtime, scope)
    finally:
        runtime.close()
    assert "handoff_bundle refused" in str(error.value)
    assert "No bundle was written." in str(error.value)
    assert _marker(outside) == {"marker.txt"}


def test_symlinked_bundle_directory_is_refused(tmp_path):
    """Blocker 2: a rebuild must refuse a symlinked bundle directory instead
    of rmtree-ing through it into the outside directory."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    _bundle(runtime, scope)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "marker.txt").write_text("keep me")
    shutil.rmtree(run_dir / "handoff" / scope["scope_id"])
    os.symlink(outside, run_dir / "handoff" / scope["scope_id"])
    try:
        with pytest.raises(ToolError) as error:
            _bundle(runtime, scope)
    finally:
        runtime.close()
    assert "handoff_bundle refused" in str(error.value)
    assert _marker(outside) == {"marker.txt"}


def test_symlinked_source_file_is_refused(tmp_path):
    """Blocker 2: the path file itself must be a real file in the session
    directory, never a symlink to one outside it."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    source = run_dir / scope["path_file"]
    outside = tmp_path / "outside.rl"
    outside.write_bytes(source.read_bytes())  # same digest: only the link is wrong
    source.unlink()
    os.symlink(outside, source)
    try:
        with pytest.raises(ToolError) as error:
            _bundle(runtime, scope)
    finally:
        runtime.close()
    assert "handoff_bundle refused" in str(error.value)


def test_bundle_info_never_reads_through_symlinks(tmp_path):
    """Blocker 2 (viewer): a symlinked brief.md or handoff directory must
    never surface outside file contents as viewer data."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    _bundle(runtime, scope)
    outside = tmp_path / "outside-secret.md"
    outside.write_text("OUTSIDE MARKER")
    brief = run_dir / "handoff" / scope["scope_id"] / "brief.md"
    brief.unlink()
    os.symlink(outside, brief)
    try:
        assert bundle_info(run_dir, repository="demo/shop") is None
    finally:
        runtime.close()

    # And a handoff directory replaced wholesale by a symlink to a fake tree.
    run_dir2 = tmp_path / "run2"
    fake = tmp_path / "fake-tree" / "fake-scope"
    fake.mkdir(parents=True)
    (fake / "manifest.json").write_text(json.dumps({"scope_id": "fake", "files": []}))
    (fake / "brief.md").write_text("OUTSIDE MARKER")
    run_dir2.mkdir()
    os.symlink(tmp_path / "fake-tree", run_dir2 / "handoff")
    assert bundle_info(run_dir2, repository="demo/shop") is None


# -- review fixes: copy first, verify the copy -------------------------------


def test_source_replaced_after_hashing_cannot_change_the_bundle(tmp_path, monkeypatch):
    """Blocker 3: whatever happens to the source mid-build, the published
    bundle is either refused or byte-exact to the frozen digest — never a
    falsely described 'verified' copy."""
    import karto.handoff_bundle as handoff_bundle

    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    source = run_dir / scope["path_file"]
    original = source.read_bytes()
    real_read = handoff_bundle._read_at
    swapped = {"done": False}

    def racing_read(parent_fd, name, limit):
        data = real_read(parent_fd, name, limit)
        if not swapped["done"] and name == scope["path_file"]:
            # Replace the source right after it was read: whatever the build
            # does next, the published bytes must still be the frozen ones.
            swapped["done"] = True
            source.write_bytes(original + b"\nswapped\n")
        return data

    monkeypatch.setattr(handoff_bundle, "_read_at", racing_read)
    try:
        try:
            result = _bundle(runtime, scope)
        except ToolError as error:
            # A refusal is a valid outcome; a lying bundle is not.
            assert "handoff_bundle refused" in str(error.value)
            bundle = run_dir / "handoff" / scope["scope_id"]
            if bundle.exists():
                copy = bundle / scope["path_file"]
                assert copy.read_bytes() == original
        else:
            bundle = Path(result["bundle_dir"])
            copy = bundle / scope["path_file"]
            assert copy.read_bytes() == original
            assert hashlib.sha256(copy.read_bytes()).hexdigest() == scope["path_sha256"]
            manifest = json.loads((bundle / "manifest.json").read_text())
            for entry in manifest["files"]:
                assert entry["sha256"] == hashlib.sha256((bundle / entry["name"]).read_bytes()).hexdigest()
            answers = run_dir / "answers.jsonl"
            from karto.handoff import verify_evidence
            assert verify_evidence(answers, copy) == 0
    finally:
        runtime.close()


def test_a_tampered_source_preserves_the_previous_bundle(tmp_path):
    """Guard: a plain tamper refuses and leaves the earlier bundle intact."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    good = _bundle(runtime, scope)
    source = run_dir / scope["path_file"]
    source.write_bytes(source.read_bytes() + b"x")
    try:
        with pytest.raises(ToolError):
            _bundle(runtime, scope)
    finally:
        runtime.close()
    bundle = Path(good["bundle_dir"])
    assert hashlib.sha256((bundle / scope["path_file"]).read_bytes()).hexdigest() == scope["path_sha256"]


# -- review follow-up: falsy malformed settings ------------------------------


@pytest.mark.parametrize("handoff", [False, 0, "", "nope", []])
def test_a_falsy_or_malformed_handoff_setting_is_rejected(tmp_path, handoff):
    with pytest.raises(ValueError, match="handoff"):
        build_runtime(
            _config(tmp_path, targets=None, handoff=handoff),
            evidence_root=tmp_path / "evidence",
        )


@pytest.mark.parametrize("targets", [False, 0, "", {}, 5])
def test_a_falsy_or_malformed_targets_setting_is_rejected(tmp_path, targets):
    with pytest.raises(ValueError, match="handoff.targets"):
        build_runtime(
            _config(tmp_path, targets=None, handoff={"targets": targets}),
            evidence_root=tmp_path / "evidence",
        )


# -- re-review fixes: containment --------------------------------------------


def _hook_cleanup(monkeypatch, target_dir: Path, decoy_root: Path, prefix: str):
    """Deterministic hook: when the implementation's cleanup runs for a
    ``<prefix>*`` entry, first replace ``target_dir`` with a symlink to
    ``decoy_root`` (holding a decoy ``<prefix>*`` directory with a marker),
    then let the cleanup proceed. Cleanup that re-resolves the path deletes
    the outside marker; cleanup anchored to an open handle cannot."""
    import karto.handoff_bundle as handoff_bundle

    real_rmtree = shutil.rmtree
    real_remove = getattr(handoff_bundle, "_remove_tree_at", None)
    state = {"done": False, "name": None}

    def swap(name):
        if state["done"] or not str(name).startswith(prefix):
            return
        state["done"] = True
        state["name"] = name
        decoy = decoy_root / name
        decoy.mkdir()
        (decoy / "marker.txt").write_text("keep me")
        os.rename(target_dir, target_dir.parent / (target_dir.name + "-real"))
        os.symlink(decoy_root, target_dir)

    def rmtree_hook(path, *args, **kwargs):
        swap(Path(path).name)
        return real_rmtree(path, *args, **kwargs)

    def remove_hook(parent_fd, name, *args, **kwargs):
        swap(name)
        return real_remove(parent_fd, name, *args, **kwargs) if real_remove else None

    monkeypatch.setattr(shutil, "rmtree", rmtree_hook)
    if real_remove is not None:
        monkeypatch.setattr(handoff_bundle, "_remove_tree_at", remove_hook)
    return state


def test_cleanup_after_publish_cannot_delete_outside(tmp_path, monkeypatch):
    """Item 1: replacing the handoff directory between the publication rename
    and the stale cleanup must not let cleanup delete anything outside."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    _bundle(runtime, scope)  # the first bundle: the rebuild displaces it
    outside = tmp_path / "outside"
    outside.mkdir()
    state = _hook_cleanup(monkeypatch, run_dir / "handoff", outside, ".stale-")
    try:
        _bundle(runtime, scope)  # publishes, then cleans the displaced copy
    finally:
        os.unlink(run_dir / "handoff")
        os.rename(run_dir / "handoff-real", run_dir / "handoff")
        runtime.close()
    assert state["done"], "the cleanup hook never fired"
    assert (outside / state["name"] / "marker.txt").exists()


def test_cleanup_after_a_refused_build_cannot_delete_outside(tmp_path, monkeypatch):
    """Item 1: the refusal cleanup must delete only the staging directory
    this build created, by handle, never through a re-resolved path."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    source = run_dir / scope["path_file"]
    source.write_bytes(source.read_bytes() + b"x")  # force a digest refusal
    outside = tmp_path / "outside"
    outside.mkdir()
    state = _hook_cleanup(monkeypatch, run_dir, outside, ".staging-")
    try:
        with pytest.raises(ToolError):
            _bundle(runtime, scope)
    finally:
        os.unlink(run_dir)
        os.rename(run_dir.parent / (run_dir.name + "-real"), run_dir)
        runtime.close()
    assert state["done"], "the cleanup hook never fired"
    assert (outside / state["name"] / "marker.txt").exists()


@pytest.mark.parametrize("level", ["run", "root"])
def test_symlinked_ancestor_directories_are_refused(tmp_path, level):
    """Item 2: an ancestor replaced by a symlink (the run directory or the
    evidence root) must refuse both the tool and the viewer, never write or
    read through the link outside the configured root."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    root = run_dir.parent
    _bundle(runtime, scope)
    moved = tmp_path / "moved-tree"
    target = run_dir if level == "run" else root
    os.rename(target, moved)
    os.symlink(moved, target)
    try:
        with pytest.raises(ToolError) as error:
            _bundle(runtime, scope)
        assert "handoff_bundle refused" in str(error.value)
        assert bundle_info(run_dir, repository="demo/shop") is None
    finally:
        os.unlink(target)
        os.rename(moved, target)
        runtime.close()


def test_rebuilt_mcp_config_selects_the_new_bundle_copy(tmp_path):
    """Item 3: a rebuild must name its own verified copy in mcp.json, even
    when the previous copy was replaced by a symlink to an outside file."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    first = _bundle(runtime, scope)
    bundle = Path(first["bundle_dir"])
    outside = tmp_path / "outside.rl"
    outside.write_bytes(b"outside bytes")
    copy = bundle / scope["path_file"]
    copy.unlink()
    os.symlink(outside, copy)
    try:
        result = _bundle(runtime, scope)
    finally:
        runtime.close()
    config = json.loads((Path(result["bundle_dir"]) / "mcp.json").read_text())
    args = config["mcpServers"]["incident-evidence"]["args"]
    new_copy = bundle / scope["path_file"]
    assert args[-1] == str(new_copy)
    assert os.path.realpath(args[-1]) == str(new_copy)
    assert new_copy.is_file() and not new_copy.is_symlink()
    assert hashlib.sha256(new_copy.read_bytes()).hexdigest() == scope["path_sha256"]


def test_bundle_info_refuses_an_outside_config_pointer(tmp_path):
    """Item 3: the viewer must refuse a bundle whose path copy (and so its
    mcp.json pointer) resolves outside the bundle directory."""
    runtime, scope = _frozen(tmp_path)
    run_dir = Path(runtime.ledger.directory)
    result = _bundle(runtime, scope)
    bundle = Path(result["bundle_dir"])
    outside = tmp_path / "outside.rl"
    outside.write_bytes(b"outside bytes")
    copy = bundle / scope["path_file"]
    copy.unlink()
    os.symlink(outside, copy)
    try:
        assert bundle_info(run_dir, repository="demo/shop") is None
    finally:
        runtime.close()


# -- re-review fixes: the evidence root by construction --------------------


def test_an_ancestor_swapped_mid_build_cannot_redirect_the_bundle(tmp_path, monkeypatch):
    """Probe port (review of 44fab64): replacing an ancestor of the evidence
    root while the tool runs must never land the bundle outside the
    configured root. The hook swaps the ancestor around one open — the check-
    to-open window of the previous implementation and the component open of
    the anchored walk alike — and restores it immediately after."""
    from karto.config import build_runtime as _build

    tmp_path = Path(os.path.realpath(tmp_path))
    runtime = _build(_config(tmp_path), evidence_root=tmp_path / "a" / "evidence")

    async def scenario(client):
        await _investigate(client)
        return (await client.call_tool("fix_scope", {})).structured_content

    scope = _run(runtime, scenario)
    run_dir = Path(runtime.ledger.directory)
    root = str(run_dir.parent)
    a, a_real, evil = tmp_path / "a", tmp_path / "a-real", tmp_path / "evil"
    shutil.copytree(a, evil)  # an outside tree with the same layout
    real_open = os.open
    state = {"swapped": 0}

    def hook_open(path, *args, **kwargs):
        name = str(path)
        if state["swapped"] or name not in (root, "a"):
            return real_open(path, *args, **kwargs)
        state["swapped"] += 1
        os.rename(a, a_real)
        os.symlink(evil, a)
        try:
            return real_open(path, *args, **kwargs)
        finally:
            os.unlink(a)
            os.rename(a_real, a)

    monkeypatch.setattr(os, "open", hook_open)
    try:
        try:
            result = _bundle(runtime, scope)
        except ToolError:
            result = None  # a refusal is fine; a write outside is not
    finally:
        monkeypatch.undo()
        runtime.close()
    assert state["swapped"], "the swap hook never fired"
    outside = evil / "evidence" / run_dir.name / "handoff" / scope["scope_id"] / "manifest.json"
    assert not outside.exists(), "bundle written outside the evidence root"
    if result is not None:  # a success must land in the configured tree
        assert (run_dir / "handoff" / scope["scope_id"] / "manifest.json").exists()


def test_user_evidence_root_resolves_at_startup(tmp_path, monkeypatch):
    """Minor (review of 44fab64): the bundled-demo evidence root must be
    resolved once, or a symlinked base makes every bundle call refuse."""
    from karto.resources import user_evidence_root

    real = tmp_path / "real-share"
    real.mkdir()
    os.symlink(real, tmp_path / "share")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    root = user_evidence_root()
    assert os.path.realpath(root) == str(root)
