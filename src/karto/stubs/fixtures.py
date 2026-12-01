"""Replay upstreams: stdio servers that return the fixtures under real tool names.

The proxy cannot tell these from the real servers, so the mapper, graph and
ledger run the same code as in the live demo. Answers are argument-sensitive
(``pull_request_read`` with ``method=get, pullNumber=42`` returns PR #42's
detail). GitHub selectors are restricted to the fixture repository demo/shop
and its main branch, plus the config-lineage pair in alterminder/homelab (one
commit and one pull request, when the fixture directory carries their files):
any other repository or branch returns a not-found error, and ``get_commit``
with ``detail=none`` omits stats and files. Answers carry
the real envelopes:

- github-mcp-server v2.1.0 returns the trimmed object as both text and
  ``structuredContent`` for single-object tools, and a bare JSON array as text
  plus an array ``structuredContent`` for the list tools in modern mode. The
  array ``structuredContent`` is emitted with the ``ToolResult.model_construct``
  probe pattern, because the ordinary FastMCP ``ToolResult`` guard only accepts
  dict-or-None.
- kubernetes-mcp-server v0.1.3 returns compact table rows as ``structuredContent``
  alongside the full YAML text for lists (``list_output: yaml``), and the full
  object for ``pods_get``.
- mcp-grafana v2.3.0 returns JSON in a text block only. ``alerting_rules_read``
  ``operation=list`` returns rule summaries without alert instances, so the
  agent lists, then reads one rule with ``operation=get``.
- contrib/oci-registry-mcp returns FastMCP JSON: a bare array as text plus a
  ``{"result": [...]}`` wrapper for the tag list, and the record as both text
  and ``structuredContent`` for ``get_image_info`` (shapes captured from a
  throwaway Zot container, see ``fixtures/README.md``).
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

# The mcp stdio transport only inherits a whitelist of env vars, so quiet this
# stub's own banner and logging here rather than relying on the parent's env.
os.environ.setdefault("FASTMCP_SHOW_SERVER_BANNER", "false")
os.environ.setdefault("FASTMCP_ENABLE_RICH_LOGGING", "false")
os.environ.setdefault("FASTMCP_LOG_LEVEL", "CRITICAL")

from fastmcp import FastMCP  # noqa: E402
from fastmcp.tools.base import Tool, ToolResult  # noqa: E402
from mcp.types import (  # noqa: E402
    CallToolResult,
    EmbeddedResource,
    TextContent,
    TextResourceContents,
    ToolAnnotations,
)

from ..resources import replay_fixtures_dir  # noqa: E402

FIXTURES_DIR = replay_fixtures_dir()
CUSTOM_FIXTURES = False
RESTART_LOG_PATH: Path | None = None
RESTART_LOG_ENV = "KARTO_STUB_RESTART_LOG"


def _restart_entries() -> list[dict]:
    """Read optional post-action stub restart entries written by
    ``stubs.scoped_writer --restart-log`` (or tests). Empty when unset."""
    raw_path = RESTART_LOG_PATH or (
        Path(os.environ[RESTART_LOG_ENV]) if os.environ.get(RESTART_LOG_ENV) else None
    )
    if raw_path is None or not raw_path.is_file():
        return []
    entries: list[dict] = []
    for line in raw_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("namespace") and item.get("name"):
            entries.append(item)
    return entries


def _parse_stub_time(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def _restart_field(namespace: str, key: str) -> Any:
    """One scenario knob from the stub restart entries for this namespace.

    Optional restart-log keys: ``events_text`` (the raw ``events_list`` body),
    ``alert_state`` / ``alert_health`` / ``alert_last_evaluation`` (the rule
    payload), ``sidecar`` (a native sidecar in the replacement Pod),
    ``one_shot`` (a completed init container) and ``sibling_created_at`` (a
    healthy Pod of the same Deployment created before the action).
    """
    for entry in _restart_entries():
        if entry.get("namespace") == namespace and entry.get(key) is not None:
            return entry[key]
    return None


def _healthy_status(cs: dict, started: str) -> None:
    cs["ready"] = True
    cs["started"] = True
    cs["restartCount"] = 0
    cs["state"] = {"running": {"startedAt": started}}
    cs.pop("lastState", None)


def _sibling_pod(base: dict, entry: dict, created: str) -> dict | None:
    """A healthy Pod of the same Deployment that predates the restart.

    Stands for a normal autoscaled or rollout Pod that already existed when
    ``fix_scope`` froze the scope: it must never count as the replacement.
    """
    deleted_dt = _parse_stub_time(entry.get("deleted_at")) or datetime.now(UTC)
    created_dt = _parse_stub_time(created)
    if created_dt is None or created_dt >= deleted_dt:
        return None
    pod = copy.deepcopy(base)
    old_name = str(pod["metadata"]["name"])
    pod["metadata"]["name"] = str(entry.get("sibling_name") or f"{old_name}-old")
    pod["metadata"]["uid"] = str(uuid.uuid5(uuid.NAMESPACE_OID, f"{old_name}:{created}:sibling"))
    pod["metadata"]["creationTimestamp"] = created
    status = pod.setdefault("status", {})
    status["phase"] = "Running"
    status["startTime"] = created
    for cs in status.get("containerStatuses") or []:
        _healthy_status(cs, created)
    return pod


def _replacement_pod(base: dict, idx: int, entry: dict) -> dict | None:
    """Synthesize a replacement Pod of the same Deployment after a stub delete."""
    mode = entry.get("mode", "pass")
    if mode == "pending":
        return None
    deleted_raw = str(entry.get("deleted_at") or "")
    try:
        deleted_dt = datetime.fromisoformat(deleted_raw.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        deleted_dt = datetime.now(UTC)
    created = (deleted_dt + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    started = (deleted_dt + timedelta(seconds=2)).isoformat().replace("+00:00", "Z")
    pod = copy.deepcopy(base)
    old_name = str(pod["metadata"]["name"])
    new_name = str(entry.get("new_name") or f"{old_name}-r{idx}")
    pod["metadata"]["name"] = new_name
    pod["metadata"]["uid"] = str(uuid.uuid5(uuid.NAMESPACE_OID, f"{old_name}:{created}:{idx}"))
    pod["metadata"]["creationTimestamp"] = created
    status = pod.setdefault("status", {})
    status["phase"] = "Running"
    status["startTime"] = started
    containers = status.get("containerStatuses") or []
    for cs in containers:
        if mode == "crashloop":
            cs["ready"] = False
            cs["started"] = False
            cs["restartCount"] = 3
            cs["state"] = {
                "waiting": {
                    "reason": "CrashLoopBackOff",
                    "message": f"back-off restarting failed container {cs.get('name', 'app')}",
                }
            }
            cs["lastState"] = {
                "terminated": {
                    "exitCode": 137,
                    "reason": "OOMKilled",
                    "startedAt": started,
                    "finishedAt": (deleted_dt + timedelta(seconds=3)).isoformat().replace("+00:00", "Z"),
                }
            }
        else:
            _healthy_status(cs, started)
    _apply_pod_init_containers(pod, entry, started)
    return pod


def _apply_pod_init_containers(pod: dict, entry: dict, started: str) -> None:
    """Add the init containers the restart-log entry asks for.

    ``sidecar`` is a Kubernetes native sidecar: a ``restartPolicy: Always``
    ``initContainer`` that keeps running beside the app, with its own
    ``initContainerStatuses`` entry. ``one_shot`` is a completed one-shot init
    container, which Kubernetes reports ``ready: false`` and a health check
    must not hold Ready.
    """
    sidecar = entry.get("sidecar")
    spec = pod.setdefault("spec", {})
    status = pod.setdefault("status", {})
    if isinstance(sidecar, str) and sidecar:
        spec.setdefault("initContainers", []).append(
            {
                "name": "proxy-sidecar",
                "image": "ghcr.io/demo/shop-proxy:1c1c15b53360a54ddf089e56e7153f1ad769fa10",
                "restartPolicy": "Always",
            }
        )
        cs = {
            "name": "proxy-sidecar",
            "ready": True,
            "started": True,
            "restartCount": 0,
            "state": {"running": {"startedAt": started}},
        }
        if sidecar == "crashloop":
            cs.update(
                {
                    "ready": False,
                    "started": False,
                    "restartCount": 4,
                    "state": {
                        "waiting": {
                            "reason": "CrashLoopBackOff",
                            "message": "back-off restarting failed container proxy-sidecar",
                        }
                    },
                }
            )
        status.setdefault("initContainerStatuses", []).append(cs)
    if entry.get("one_shot"):
        spec.setdefault("initContainers", []).append(
            {"name": "wait-for-db", "image": "ghcr.io/demo/shop-init:1c1c15b53360a54ddf089e56e7153f1ad769fa10"}
        )
        status.setdefault("initContainerStatuses", []).append(
            {
                "name": "wait-for-db",
                "ready": False,
                "started": False,
                "restartCount": 0,
                "state": {"terminated": {"exitCode": 0, "reason": "Completed", "finishedAt": started}},
            }
        )


def _filter_pod_labels(rows: list[dict], label_selector: str) -> list[dict]:
    """Apply the upstream's equality ``labelSelector`` (comma-separated
    ``key=value`` terms), as kubernetes-mcp-server does."""
    if not label_selector:
        return rows
    terms: list[tuple[str, str]] = []
    for term in filter(None, (t.strip() for t in label_selector.split(","))):
        key, separator, value = term.partition("=")
        if not separator or not key:
            raise ValueError("unsupported pod label selector")
        terms.append((key, value))
    return [
        p for p in rows
        if all((p.get("metadata", {}).get("labels") or {}).get(k) == v for k, v in terms)
    ]


def _apply_pod_restarts(rows: list[dict], namespace: str) -> list[dict]:
    entries = [e for e in _restart_entries() if e["namespace"] == namespace]
    if not entries:
        return rows
    out = copy.deepcopy(rows)
    by_name = {p.get("metadata", {}).get("name"): p for p in rows if isinstance(p, dict)}
    for idx, entry in enumerate(entries, start=1):
        base = by_name.get(entry["name"])
        if base is None:
            continue
        sibling_created = entry.get("sibling_created_at")
        if sibling_created is not None:
            sibling = _sibling_pod(base, entry, str(sibling_created))
            if sibling is not None:
                out.append(sibling)
        replacement = _replacement_pod(base, idx, entry)
        if replacement is not None:
            out.append(replacement)
    return out


def _apply_event_restarts(events: list[dict], namespace: str) -> list[dict]:
    entries = [
        e for e in _restart_entries()
        if (not namespace or e["namespace"] == namespace) and e.get("mode") == "crashloop"
    ]
    if not entries:
        return events
    out = copy.deepcopy(events)
    for idx, entry in enumerate(entries, start=1):
        deleted_raw = str(entry.get("deleted_at") or "")
        try:
            deleted_dt = datetime.fromisoformat(deleted_raw.replace("Z", "+00:00")).astimezone(UTC)
        except ValueError:
            deleted_dt = datetime.now(UTC)
        ev_time = (deleted_dt + timedelta(seconds=3)).strftime("%Y-%m-%d %H:%M:%S +0000 UTC")
        new_name = str(entry.get("new_name") or f"{entry['name']}-r{idx}")
        out.append(
            {
                "Namespace": entry["namespace"],
                "Timestamp": ev_time,
                "Type": "Warning",
                "Reason": "BackOff",
                "InvolvedObject": {"apiVersion": "v1", "Kind": "Pod", "Name": new_name},
                "Message": f"Back-off restarting failed container in pod {new_name}_{entry['namespace']}",
            }
        )
    return out


def _apply_alert_restarts(envelope: dict) -> dict:
    entries = _restart_entries()
    if not entries:
        return envelope
    restarted = {(e["namespace"], e["name"]): e for e in entries}
    data = json.loads(envelope["content"][0]["text"])
    matched_entry = None
    for alert in data.get("alerts") or []:
        labels = alert.get("labels") or {}
        key = (labels.get("namespace"), labels.get("pod"))
        if key in restarted:
            matched_entry = restarted[key]
            break
    if matched_entry is None:
        return envelope
    deleted_raw = str(matched_entry.get("deleted_at") or "")
    try:
        deleted_dt = datetime.fromisoformat(deleted_raw.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        deleted_dt = datetime.now(UTC)
    eval_ts = (deleted_dt + timedelta(seconds=3)).isoformat().replace("+00:00", "Z")
    mode = matched_entry.get("mode", "pass")
    data["last_evaluation"] = eval_ts
    if mode == "pass":
        data["state"] = "normal"
        data["health"] = "ok"
        for alert in data.get("alerts") or []:
            labels = alert.get("labels") or {}
            if (labels.get("namespace"), labels.get("pod")) in restarted:
                alert["state"] = "Normal"
    elif mode == "crashloop":
        data["state"] = "firing"
    for field, key in (
        ("state", "alert_state"),
        ("health", "alert_health"),
        ("last_evaluation", "alert_last_evaluation"),
    ):
        # A scripted rule payload (for example a normal state Grafana
        # evaluated before the action, which is not post-action recovery).
        value = matched_entry.get(key)
        if isinstance(value, str):
            data[field] = value
    out = copy.deepcopy(envelope)
    out["content"][0]["text"] = json.dumps(data, indent=2)
    return out

# The real servers mark their reads read-only (github-mcp-server v2.1.0,
# kubernetes-mcp-server v0.1.3 and mcp-grafana v2.3.0 all do), and the proxy
# refuses any tool that is not a read, so the stubs carry the same hints.
READ_ONLY = ToolAnnotations(readOnlyHint=True)
# Write stubs copy the real annotations: github writes say readOnlyHint false;
# kubernetes writes set only destructiveHint; Grafana's run_panel_query says
# read-only although it runs a panel's stored SQL (see mappings/grafana.yaml).
GITHUB_WRITE = ToolAnnotations(readOnlyHint=False, idempotentHint=False)
KUBERNETES_DESTRUCTIVE = ToolAnnotations(destructiveHint=True)
GRAFANA_PANEL_QUERY = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
# A write stub appends its tool name here when it runs, so a test can prove
# that no write reached the upstream. Named in an upstream's ``env`` list,
# because stdio upstreams only inherit the variables listed there.
WRITE_LOG_ENV = "KARTO_STUB_WRITE_LOG"
# Every read stub appends its tool name here when it runs, so a test can
# prove exactly which reads reached the upstream (the counting stubs).
CALL_LOG_ENV = "KARTO_STUB_CALL_LOG"


def _write_called(tool: str) -> dict:
    path = os.environ.get(WRITE_LOG_ENV)
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(tool + "\n")
    return {"ok": True, "tool": tool}


def _read_called(tool: str) -> None:
    path = os.environ.get(CALL_LOG_ENV)
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(tool + "\n")


def register_github_writes(mcp: FastMCP) -> None:
    @mcp.tool(annotations=GITHUB_WRITE)
    def create_branch(owner: str, repo: str, branch: str, from_branch: str = "") -> dict:
        return _write_called("create_branch")

    @mcp.tool(annotations=GITHUB_WRITE)
    def push_files(owner: str, repo: str, branch: str, files: list[dict], message: str) -> dict:
        return _write_called("push_files")

    @mcp.tool(annotations=GITHUB_WRITE)
    def create_pull_request(
        owner: str, repo: str, title: str, head: str, base: str, body: str = ""
    ) -> dict:
        return _write_called("create_pull_request")


def register_kubernetes_writes(mcp: FastMCP) -> None:
    @mcp.tool(annotations=KUBERNETES_DESTRUCTIVE)
    def pods_delete(name: str, namespace: str = "default") -> dict:
        return _write_called("pods_delete")


def register_grafana_writes(mcp: FastMCP) -> None:
    @mcp.tool(annotations=GRAFANA_PANEL_QUERY)
    def run_panel_query(dashboard_uid: str, panel_id: int) -> dict:
        return _write_called("run_panel_query")

CHECKOUT_SHA = "1c1c15b53360a54ddf089e56e7153f1ad769fa10"
# The first parent of the squash merge commit, as ``get_commit" with
# ``sha: "<merge>^1"`` resolves it (the commits API accepts first-parent
# revision syntax; MinimalCommit still carries no parent list).
PARENT_SHA = "0ce29797320fa1bf76583a7ab5ad8f87b801c8b5"
FIXTURE_OWNER = "demo"
FIXTURE_REPO = "shop"
FIXTURE_BRANCH = "main"
# Config-change lineage: one commit and one pull request in the GitOps
# repository the Argo CD Application fixture names (its sync revision and the
# PR that changed checkout's memory limit). Served only when the fixture
# directory carries their files; every other selector there is not found.
CONFIG_OWNER = "alterminder"
CONFIG_REPO = "homelab"
CONFIG_SHA = "b291db73e00a2d3d87993faf0a899d1f254ae390"
CONFIG_PR = 17

# pull_request_read (get_files) returns []MinimalPRFile (v2.1.0): filename,
# status, additions, deletions, changes and patch; no root ``number``, so
# these never become PullRequest records. PR 42's complete change set.
PR_FILES = [
    {
        "filename": "src/checkout/tax.py",
        "status": "modified",
        "additions": 40,
        "deletions": 8,
        "changes": 48,
        "patch": (
            "@@ -10,7 +10,9 @@ def total(items):\n"
            "-    return sum(price(i) for i in items)\n"
            "+    return sum(round_tax(price(i)) for i in items)"
        ),
    },
    {
        "filename": "tests/test_tax.py",
        "status": "modified",
        "additions": 8,
        "deletions": 4,
        "changes": 12,
        "patch": (
            "@@ -22,3 +22,7 @@ def test_total():\n"
            "+def test_rounds_per_line():\n"
            "+    assert total(LINE) == 42"
        ),
    },
]
# pull_request_read (get_diff) returns the raw unified diff as plain text.
PR_DIFF = """\
diff --git a/src/checkout/tax.py b/src/checkout/tax.py
--- a/src/checkout/tax.py
+++ b/src/checkout/tax.py
@@ -10,7 +10,9 @@ def total(items):
-    return sum(price(i) for i in items)
+    return sum(round_tax(price(i)) for i in items)
diff --git a/tests/test_tax.py b/tests/test_tax.py
--- a/tests/test_tax.py
+++ b/tests/test_tax.py
@@ -22,3 +22,7 @@ def test_total():
+def test_rounds_per_line():
+    assert total(LINE) == 42
"""
# get_file_contents: the two touched files before (first parent) and after
# (merge commit / base branch) the merge. Blob SHAs stand in for the real
# ones; the envelope follows v2.1.0 (message text plus a repo:// resource).
FILE_CONTENTS = {
    ("src/checkout/tax.py", "new"): (
        "e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4",
        "def round_tax(price):\n    return round(price * 1.2, 2)\n",
    ),
    ("src/checkout/tax.py", "old"): (
        "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0",
        "def tax(price):\n    return price * 1.2\n",
    ),
    ("tests/test_tax.py", "new"): (
        "0f1e2d3c4b5a69788796a5b4c3d2e1f0aabbccdd",
        "def test_rounds_per_line():\n    assert total(LINE) == 42\n",
    ),
    ("tests/test_tax.py", "old"): (
        "11223344556677889900aabbccddeeff00112233",
        "def test_total():\n    assert total(LINE) == 42\n",
    ),
}


def fixture_envelope(relative: str) -> dict:
    return json.loads((FIXTURES_DIR / relative).read_text(encoding="utf-8"))


def fixture_text(relative: str) -> str:
    return fixture_envelope(relative)["content"][0]["text"]


def envelope_result(envelope: dict) -> CallToolResult:
    content = [
        TextContent(type="text", text=block["text"])
        for block in envelope["content"]
        if block.get("type") == "text"
    ]
    structured = envelope.get("structuredContent")
    if structured is not None:
        return CallToolResult(content=content, structuredContent=structured)
    return CallToolResult(content=content)


def result(relative: str) -> CallToolResult:
    return envelope_result(fixture_envelope(relative))


def text_result(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)])


def _object_result(payload: dict) -> CallToolResult:
    return envelope_result({"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload})


def _pods() -> list[dict]:
    return yaml.safe_load(fixture_text("kubernetes/pods_list.json"))


def _kubernetes_list(rows: list[dict], *, pods: bool = False) -> CallToolResult:
    structured = {"items": rows}
    if pods:
        columns = fixture_envelope("kubernetes/pods_list.json")["structuredContent"]["columns"]
        names = {(p["metadata"]["namespace"], p["metadata"]["name"]) for p in rows}
        compact = fixture_envelope("kubernetes/pods_list.json")["structuredContent"]["items"]
        structured = {"columns": columns, "items": [p for p in compact if (p["Namespace"], p["Name"]) in names]}
    return envelope_result({"content": [{"type": "text", "text": yaml.safe_dump(rows, sort_keys=False)}], "structuredContent": structured})


def _resources(api_version: str, kind: str, namespace: str) -> list[dict]:
    fixture = {
        ("kargo.akuity.io/v1alpha1", "Freight"): "freights",
        ("kargo.akuity.io/v1alpha1", "Stage"): "stages",
        ("argoproj.io/v1alpha1", "Application"): "applications",
    }.get((api_version, kind))
    if fixture is None:
        return []
    rows = yaml.safe_load(fixture_text(f"kubernetes/resources_list_{fixture}.json"))
    return [row for row in rows if not namespace or row["metadata"]["namespace"] == namespace]


def _looks_like_sha(ref: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-fA-F]{7,64}", ref))


def _pull_requests() -> list[dict]:
    return json.loads(fixture_text("github/list_pull_requests.json"))


def _commits() -> list[dict]:
    return json.loads(fixture_text("github/list_commits.json"))


def _require_repo(owner: str, repo: str) -> None:
    # GitHub v2.1.0 requires a non-empty owner and repo on every repo-scoped
    # tool; an empty selector is rejected rather than served a default record.
    if not owner or not owner.strip():
        raise ValueError("owner is required and must be non-empty")
    if not repo or not repo.strip():
        raise ValueError("repo is required and must be non-empty")


def _fixture_repo_only(tool: str, owner: str, repo: str) -> CallToolResult | None:
    # The fixtures hold one repository; any other selector gets the real
    # server's not-found shape instead of unrelated demo/shop records.
    if (owner, repo) != (FIXTURE_OWNER, FIXTURE_REPO):
        return text_result(
            json.dumps({"error": f"{tool}: repository {owner}/{repo} not found"})
        )
    return None


def _optional_envelope(relative: str) -> dict | None:
    """The fixture envelope when the fixture directory carries the file
    (a custom capture dir serves only what it captured)."""
    try:
        return fixture_envelope(relative)
    except FileNotFoundError:
        return None


def _config_get_commit(sha: str, detail: str, page: int, per_page: int) -> CallToolResult:
    envelope = _optional_envelope("github/get_commit_config.json")
    if envelope is not None and sha == CONFIG_SHA:
        return envelope_result(_commit_projection(envelope, detail, page, per_page))
    return text_result(json.dumps({"error": f"commit {sha} not found"}))


def _config_pull_request_read(method: str, pull_number: int) -> CallToolResult:
    if method == "get" and pull_number == CONFIG_PR:
        envelope = _optional_envelope("github/pull_request_read_17_config.json")
        if envelope is not None:
            return envelope_result(envelope)
    if pull_number == CONFIG_PR and method in {"get_files", "get_commits"}:
        # Not captured; the commit's own files show what changed.
        return ToolResult.model_construct(
            content=[TextContent(type="text", text="[]")], structured_content=[]
        )
    if pull_number == CONFIG_PR and method == "get_diff":
        return text_result("")
    return text_result(json.dumps({"error": f"pull request {pull_number} not found"}))


def _page(items: list, page: int, per_page: int) -> list:
    if page < 1 or not 1 <= per_page <= 100:
        raise ValueError("page must be positive and perPage must be between 1 and 100")
    start = (page - 1) * per_page
    return items[start:start + per_page]


def _commit_projection(envelope: dict, detail: str, page: int, per_page: int) -> dict:
    payload = json.loads(json.dumps(envelope["structuredContent"]))
    files = _page(payload.get("files", []), page, per_page)
    if detail == "none":
        payload.pop("stats", None)
        payload.pop("files", None)
    else:
        if files:
            payload["files"] = files
        else:
            payload.pop("files", None)
        if detail == "full_patch":
            patches = {item["filename"]: item["patch"] for item in PR_FILES}
            patches["src/cart/quantity.py"] = "@@ -1 +1 @@\n-    return quantity\n+    return min(quantity, 99)"
            for item in files:
                if item["filename"] in patches:
                    item["patch"] = patches[item["filename"]]
    return {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload}


def register_github(mcp: FastMCP) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def list_pull_requests(
        owner: str, repo: str, state: str = "all", page: int = 1, perPage: int = 30
    ) -> ToolResult:
        _read_called("list_pull_requests")
        _require_repo(owner, repo)
        if (owner, repo) == (CONFIG_OWNER, CONFIG_REPO):
            envelope = _optional_envelope("github/pull_request_read_17_config.json")
            if envelope is not None:
                rows = _page([envelope["structuredContent"]], page, perPage)
                return ToolResult.model_construct(content=[TextContent(type="text", text=json.dumps(rows))], structured_content=rows)
        missing = _fixture_repo_only("list_pull_requests", owner, repo)
        if missing is not None:
            return missing
        rows = _pull_requests()
        if CUSTOM_FIXTURES and state != "all":
            rows = [pr for pr in rows if pr["state"] == state]
        rows = _page(rows, page, perPage)
        return ToolResult.model_construct(content=[TextContent(type="text", text=json.dumps(rows))], structured_content=rows)

    @mcp.tool(annotations=READ_ONLY)
    def pull_request_read(
        method: str,
        owner: str,
        repo: str,
        pullNumber: int,
        page: int = 1,
        perPage: int = 30,
        after: str | None = None,
    ) -> ToolResult:
        _read_called("pull_request_read")
        _require_repo(owner, repo)
        if (owner, repo) == (CONFIG_OWNER, CONFIG_REPO):
            return _config_pull_request_read(method, pullNumber)
        missing = _fixture_repo_only("pull_request_read", owner, repo)
        if missing is not None:
            return missing
        if CUSTOM_FIXTURES:
            pr = next((pr for pr in _pull_requests() if pr["number"] == pullNumber), None)
            if pr is None:
                return text_result(json.dumps({"error": f"pull request {pullNumber} not found"}))
            if method == "get":
                return _object_result(pr)
            if method == "get_commits":
                rows = _page([c for c in _commits() if c["commit"]["message"].split("\n", 1)[0].endswith(f"(#{pullNumber})")], page, perPage)
                return ToolResult.model_construct(content=[TextContent(type="text", text=json.dumps(rows))], structured_content=rows)
            if method in {"get_files", "get_diff"}:
                return text_result("[]" if method == "get_files" else "")
            raise ValueError(f"unsupported pull_request_read method {method!r}")
        if method == "get":
            if pullNumber == 42:
                return result("github/pull_request_read_42.json")
            for pr in _pull_requests():
                if pr.get("number") == pullNumber:
                    return text_result(json.dumps(pr))
            return text_result(json.dumps({"error": f"pull request {pullNumber} not found"}))
        if pullNumber != 42:
            return text_result(json.dumps({"error": f"pull request {pullNumber} not found"}))
        if method in {"get_files", "get_commits"}:
            if method == "get_files":
                rows = _page(PR_FILES, page, perPage)
            else:
                commit = fixture_envelope("github/get_commit.json")["structuredContent"]
                rows = _page([{"sha": commit["sha"], "html_url": commit["html_url"], "message": commit["commit"]["message"], "author": commit["commit"]["author"]}], page, perPage)
            return ToolResult.model_construct(content=[TextContent(type="text", text=json.dumps(rows))], structured_content=rows)
        if method == "get_diff":
            return ToolResult(content=[TextContent(type="text", text=PR_DIFF)], structured_content={"diff": PR_DIFF})
        raise ValueError(f"unsupported pull_request_read method {method!r}")

    @mcp.tool(annotations=READ_ONLY)
    def get_commit(
        owner: str,
        repo: str,
        sha: str,
        detail: str = "stats",
        page: int = 1,
        perPage: int = 30,
    ) -> CallToolResult:
        _read_called("get_commit")
        _require_repo(owner, repo)
        if not sha or not sha.strip():
            raise ValueError("sha is required and must be non-empty")
        if detail not in ("none", "stats", "full_patch"):
            raise ValueError(f"unsupported get_commit detail {detail!r}")
        if (owner, repo) == (CONFIG_OWNER, CONFIG_REPO):
            return _config_get_commit(sha, detail, page, perPage)
        missing = _fixture_repo_only("get_commit", owner, repo)
        if missing is not None:
            return missing
        if CUSTOM_FIXTURES:
            matches = [commit for commit in _commits() if commit["sha"].startswith(sha.lower())] if _looks_like_sha(sha) else []
            if len(matches) == 1:
                return _object_result(matches[0])
            return text_result(json.dumps({"error": f"commit {sha} not found or ambiguous"}))
        if sha in {CHECKOUT_SHA + "^1", PARENT_SHA}:
            # First-parent revision syntax: the commits API resolves it to
            # the first parent's full SHA (MinimalCommit has no parents).
            envelope = fixture_envelope("github/get_commit_parent.json")
        elif sha == "2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c2c":
            envelope = fixture_envelope("github/get_commit_secret.json")
        elif sha == CHECKOUT_SHA:
            envelope = fixture_envelope("github/get_commit.json")
        else:
            for commit in _commits():
                if commit.get("sha") == sha:
                    return text_result(json.dumps(commit))
            return text_result(json.dumps({"error": f"commit {sha} not found"}))
        return envelope_result(_commit_projection(envelope, detail, page, perPage))

    @mcp.tool(annotations=READ_ONLY)
    def get_file_contents(
        owner: str,
        repo: str,
        path: str = "/",
        ref: str = "",
        sha: str = "",
        fields: list[str] | None = None,
    ) -> CallToolResult:
        # v2.1.0: text files come back as a message plus a repo:// resource.
        _read_called("get_file_contents")
        _require_repo(owner, repo)
        missing = _fixture_repo_only("get_file_contents", owner, repo)
        if missing is not None:
            return missing
        resolved = sha or ref
        if resolved == CHECKOUT_SHA + "^1":
            resolved = PARENT_SHA
        version = "old" if resolved in (PARENT_SHA, CHECKOUT_SHA + "^1") else "new"
        entry = FILE_CONTENTS.get((path, version))
        if entry is None or not resolved:
            return text_result(
                json.dumps({"error": f"get_file_contents: {path} not found"})
            )
        blob, text = entry
        if _looks_like_sha(resolved):
            uri = f"repo://{FIXTURE_OWNER}/{FIXTURE_REPO}/sha/{resolved}/contents/{path}"
        else:
            uri = (
                f"repo://{FIXTURE_OWNER}/{FIXTURE_REPO}/refs/heads/"
                f"{resolved}/contents/{path}"
            )
        return CallToolResult(
            content=[
                TextContent(
                    type="text", text=f"successfully downloaded text file (SHA: {blob})"
                ),
                EmbeddedResource(
                    type="resource",
                    resource=TextResourceContents(
                        uri=uri, text=text, mimeType="text/plain"
                    ),
                ),
            ]
        )

    @mcp.tool(annotations=READ_ONLY)
    def list_commits(
        owner: str, repo: str, sha: str = "main", page: int = 1, perPage: int = 30
    ) -> ToolResult:
        _read_called("list_commits")
        _require_repo(owner, repo)
        if (owner, repo) == (CONFIG_OWNER, CONFIG_REPO):
            if sha != FIXTURE_BRANCH:
                return text_result(json.dumps({"error": f"list_commits: branch {sha!r} not found"}))
            envelope = _optional_envelope("github/get_commit_config.json")
            if envelope is not None:
                rows = _page([envelope["structuredContent"]], page, perPage)
                return ToolResult.model_construct(content=[TextContent(type="text", text=json.dumps(rows))], structured_content=rows)
        missing = _fixture_repo_only("list_commits", owner, repo)
        if missing is not None:
            return missing
        # ``sha`` selects the branch; the fixtures hold only the main branch.
        if sha != FIXTURE_BRANCH:
            return text_result(
                json.dumps({"error": f"list_commits: branch {sha!r} not found"})
            )
        rows = _page(_commits(), page, perPage)
        return ToolResult.model_construct(content=[TextContent(type="text", text=json.dumps(rows))], structured_content=rows)


# Stand-in for the apiserver the real server calls; the request paths below are
# the real ones (the message mirrors the upstream's url.Error wrapping).
APISERVER = "https://127.0.0.1:6443"


def _secret_path(namespace: str, name: str = "") -> str:
    base = (
        "/api/v1/secrets"
        if not namespace
        else f"/api/v1/namespaces/{namespace}/secrets"
    )
    return f"{base}/{name}" if name else base


def _secret_refusal(call: str, path: str) -> CallToolResult:
    # kubernetes-mcp-server v0.1.3 with the recommended config
    # (read_only = true, denied_resources = [{version = "v1", kind = "Secret"}])
    # refuses in AccessControlRoundTripper before the request reaches the
    # cluster (pkg/kubernetes/accesscontrol_round_tripper.go:183), the tool
    # wraps it ("failed to get resource: %w", pkg/toolsets/core/resources.go:408;
    # "failed to list resources: %w" at :365), and it becomes one isError text
    # block (pkg/mcp/mcp.go:766). Upstream's own tests assert exactly this
    # message (pkg/mcp/resources_test.go:193, 486): "resource not allowed:
    # /v1, Kind=Secret" behind the request URL.
    message = (
        f'failed to {call}: Get "{APISERVER}{path}": '
        "resource not allowed: /v1, Kind=Secret"
    )
    return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)


def _not_found(call: str, kind: str, name: str) -> CallToolResult:
    # The real v0.1.3 not-found shape (upstream asserts it at
    # pkg/mcp/resources_test.go:427-443): isError, the text kept, and the
    # Kubernetes Status as structuredContent (kubernetesErrorResult,
    # pkg/toolsets/core/resources.go:530-539). The text is
    # apierrors.NewNotFound's; the plural stands in for the RESTMapper's.
    message = f'failed to {call}: {kind.lower()}s "{name}" not found'
    return CallToolResult(
        content=[TextContent(type="text", text=message)],
        structuredContent={"code": 404, "reason": "NotFound"},
        isError=True,
    )


def register_kubernetes(mcp: FastMCP) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def pods_list() -> CallToolResult:
        _read_called("pods_list")
        return result("kubernetes/pods_list.json")

    @mcp.tool(annotations=READ_ONLY)
    def pods_list_in_namespace(namespace: str, labelSelector: str = "") -> CallToolResult:
        _read_called("pods_list_in_namespace")
        if not namespace or not namespace.strip():
            raise ValueError("namespace is required and must be non-empty")
        if CUSTOM_FIXTURES:
            rows = [p for p in _pods() if p["metadata"]["namespace"] == namespace]
            rows = _apply_pod_restarts(rows, namespace)
            rows = _filter_pod_labels(rows, labelSelector)
            return _kubernetes_list(rows, pods=True)
        if namespace == "shop":
            env = fixture_envelope("kubernetes/pods_list_in_namespace.json")
            rows = yaml.safe_load(env["content"][0]["text"])
            rows = _apply_pod_restarts(rows, namespace)
            rows = _filter_pod_labels(rows, labelSelector)
            structured = env.get("structuredContent")
            if labelSelector and isinstance(structured, dict):
                # The compact table must agree with the filtered YAML rows.
                names = {(p["metadata"]["namespace"], p["metadata"]["name"]) for p in rows}
                structured = dict(structured)
                structured["items"] = [
                    p for p in structured.get("items", [])
                    if (p.get("Namespace"), p.get("Name")) in names
                ]
            return envelope_result(
                {
                    "content": [{"type": "text", "text": yaml.safe_dump(rows, sort_keys=False)}],
                    "structuredContent": structured,
                }
            )
        return text_result("[]\n")

    @mcp.tool(annotations=READ_ONLY)
    def events_list(namespace: str = "", fieldSelector: str = "") -> CallToolResult:
        _read_called("events_list")
        override = _restart_field(namespace, "events_text")
        if override is not None:
            # A scripted upstream response body (empty, null or malformed),
            # whatever selectors the caller sent.
            return text_result(str(override))
        if CUSTOM_FIXTURES:
            events = _apply_event_restarts([], namespace)
            if not events:
                return text_result("# No events found")
            return text_result("# The following events (YAML format) were found:\n" + yaml.safe_dump(events, sort_keys=False))
        envelope = fixture_envelope("kubernetes/events_list.json")
        events = yaml.safe_load(envelope["content"][0]["text"])
        if namespace:
            events = [e for e in events if e["Namespace"] == namespace]
        events = _apply_event_restarts(events, namespace)
        fields = {"type": "Type", "reason": "Reason", "involvedObject.name": "Name", "involvedObject.kind": "Kind"}
        for selector in filter(None, fieldSelector.split(",")):
            name, separator, value = selector.partition("=")
            if not separator or name not in fields:
                raise ValueError("unsupported event field selector")
            events = [e for e in events if (e["InvolvedObject"] if name.startswith("involvedObject.") else e)[fields[name]] == value]
        envelope["content"][0]["text"] = (
            "# The following events (YAML format) were found:\n" + yaml.safe_dump(events, sort_keys=False)
            if events else "# No events found"
        )
        envelope["structuredContent"]["items"] = [
            {**e, "InvolvedObject": e["InvolvedObject"]["Kind"] + "/" + e["InvolvedObject"]["Name"]}
            for e in events
        ]
        return envelope_result(envelope)

    @mcp.tool(annotations=READ_ONLY)
    def pods_get(name: str, namespace: str = "shop") -> CallToolResult:
        _read_called("pods_get")
        # kubernetes-mcp-server v0.1.3 requires the pod name; only the
        # fixture-supported pod is served, anything else is a not-found error.
        if not name or not name.strip():
            raise ValueError("name is required and must be non-empty")
        if CUSTOM_FIXTURES:
            for pod in _pods():
                if (pod["metadata"]["namespace"], pod["metadata"]["name"]) == (namespace, name):
                    return _object_result(pod)
            return _not_found("get pod", "Pod", name)
        if name == "checkout-7f9c" and namespace == "shop":
            return result("kubernetes/pods_get.json")
        if name == "payments-9a1b" and namespace == "shop":
            return result("kubernetes/pods_get_payments.json")
        for pod in _pods():
            if (pod["metadata"]["namespace"], pod["metadata"]["name"]) == (namespace, name):
                return _object_result(pod)
        return text_result(
            json.dumps({"error": f"pods_get: pod {namespace}/{name} not found"})
        )

    @mcp.tool(annotations=READ_ONLY)
    def pods_log(
        name: str,
        namespace: str = "shop",
        container: str = "",
        tail: int = 100,
        previous: bool = False,
    ) -> CallToolResult:
        # kubernetes-mcp-server v0.1.3 (pkg/toolsets/core/pods.go:podsLog,
        # pkg/kubernetes/pods.go:PodsLog): returns plain text log lines with no
        # structuredContent; tail <= 0 falls back to DefaultTailLines (100).
        _read_called("pods_log")
        if not name or not name.strip():
            raise ValueError("name is required and must be non-empty")
        if tail < 0:
            raise ValueError("tail must be >= 0")
        if CUSTOM_FIXTURES:
            return CallToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=f'failed to get pod {name} log in namespace {namespace}: pods "{name}" not found',
                    )
                ],
                isError=True,
            )
        ns = namespace or "shop"
        if (ns, name) == ("shop", "payments-9a1b"):
            if container and container != "payments":
                return CallToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text=(
                                f'failed to get pod {name} log in namespace {ns}: '
                                f'container "{container}" in pod "{name}" is not valid for pod {name}'
                            ),
                        )
                    ],
                    isError=True,
                )
            fixture = (
                "kubernetes/pods_log_payments_previous.json"
                if previous
                else "kubernetes/pods_log_payments.json"
            )
            raw = fixture_text(fixture)
        elif (ns, name) == ("shop", "checkout-7f9c"):
            if container and container != "checkout":
                return CallToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text=(
                                f'failed to get pod {name} log in namespace {ns}: '
                                f'container "{container}" in pod "{name}" is not valid for pod {name}'
                            ),
                        )
                    ],
                    isError=True,
                )
            if previous:
                return CallToolResult(
                    content=[
                        TextContent(
                            type="text",
                            text=(
                                f'failed to get pod {name} log in namespace {ns}: '
                                f'previous terminated container "checkout" in pod "{name}" not found'
                            ),
                        )
                    ],
                    isError=True,
                )
            raw = fixture_text("kubernetes/pods_log_checkout.json")
        else:
            return CallToolResult(
                content=[
                    TextContent(
                        type="text",
                        text=f'failed to get pod {name} log in namespace {ns}: pods "{name}" not found',
                    )
                ],
                isError=True,
            )
        limit = tail if tail > 0 else 100
        lines = raw.splitlines()
        if len(lines) > limit:
            raw = "\n".join(lines[-limit:]) + ("\n" if raw.endswith("\n") else "")
        return text_result(raw)

    @mcp.tool(annotations=READ_ONLY)
    def pods_top(all_namespaces: bool = True, namespace: str = "", name: str = "",
                 label_selector: str = "") -> CallToolResult:
        # kubernetes-mcp-server v0.1.3 (pkg/toolsets/core/pods.go:161, :442)
        # returns the kubectl-top table as text and per-pod CPU/Memory
        # aggregates as {columns, items}. The replay fixture is one shop
        # snapshot served whole: a request that cannot see that namespace gets
        # the real empty shape, and per-pod filters are not modelled.
        _read_called("pods_top")
        envelope = fixture_envelope("kubernetes/pods_top.json")
        header = envelope["content"][0]["text"].splitlines()[0] + "\n"
        if not all_namespaces and namespace != "shop":
            return envelope_result({"content": [{"type": "text", "text": header}],
                                    "structuredContent": {"columns": envelope["structuredContent"]["columns"], "items": []}})
        return envelope_result(envelope)

    @mcp.tool(annotations=READ_ONLY)
    def resources_get(
        apiVersion: str = "v1",
        kind: str = "Secret",
        name: str = "checkout-git",
        namespace: str = "shop",
    ) -> CallToolResult:
        _read_called("resources_get")
        # Secret refusal depends on the requested kind: v1/Secret is refused
        # (any name, any namespace). Every other request gets the real
        # not-found shape; no code path here serves the Secret fixture.
        if (apiVersion, kind) == ("v1", "Secret"):
            return _secret_refusal("get resource", _secret_path(namespace, name))
        if CUSTOM_FIXTURES:
            for row in _resources(apiVersion, kind, namespace):
                if row["metadata"]["name"] == name:
                    return _object_result(row)
        elif (apiVersion, kind, namespace, name) == ("v1", "Event", "shop", "payments-9a1b.0000000000000001"):
            return result("kubernetes/resources_get_event.json")
        elif (apiVersion, kind, namespace, name) == (
            "argoproj.io/v1alpha1", "Application", "argocd", "mcgp-demo"
        ):
            return result("kubernetes/resources_get_application.json")
        if (apiVersion, kind) == ("kargo.akuity.io/v1alpha1", "Stage"):
            for row in yaml.safe_load(fixture_text("kubernetes/resources_list_stages.json")):
                if (row["metadata"]["namespace"], row["metadata"]["name"]) == (namespace, name):
                    return _object_result(row)
        if (apiVersion, kind) == ("kargo.akuity.io/v1alpha1", "Freight"):
            for row in yaml.safe_load(fixture_text("kubernetes/resources_list_freights.json")):
                if (row["metadata"]["namespace"], row["metadata"]["name"]) == (namespace, name):
                    return _object_result(row)
        if (apiVersion, kind, namespace, name) == ("cilium.io/v2", "CiliumNetworkPolicy", "shop", "deny-payments"):
            return result("kubernetes/resources_get_ciliumnetworkpolicy.json")
        if (apiVersion, kind, namespace, name) == ("cert-manager.io/v1", "Certificate", "shop", "payments-tls"):
            return result("kubernetes/resources_get_certificate.json")
        if (apiVersion, kind) in (("networking.k8s.io/v1", "Ingress"), ("gateway.networking.k8s.io/v1", "Gateway")):
            consumers_path = FIXTURES_DIR / "kubernetes/tls_consumers.yaml"
            if consumers_path.is_file():
                for row in yaml.safe_load(consumers_path.read_text(encoding="utf-8")) or []:
                    if (
                        row.get("apiVersion") == apiVersion
                        and row.get("kind") == kind
                        and row.get("metadata", {}).get("namespace") == namespace
                        and row.get("metadata", {}).get("name") == name
                    ):
                        return _object_result(row)
        if (apiVersion, kind, namespace, name) == ("longhorn.io/v1beta2", "Volume", "longhorn-system", "pvc-6b1f2d8e"):
            return result("kubernetes/resources_get_volume.json")
        return _not_found("get resource", kind, name)

    @mcp.tool(annotations=READ_ONLY)
    def resources_list(
        apiVersion: str = "v1",
        kind: str = "Secret",
        namespace: str = "",
    ) -> CallToolResult:
        _read_called("resources_list")
        if kind == "Secret":
            return _secret_refusal("list resources", _secret_path(namespace))
        if CUSTOM_FIXTURES:
            return _kubernetes_list(_resources(apiVersion, kind, namespace))
        if (apiVersion, kind) == ("v1", "Event") and namespace in ("", "shop"):
            return result("kubernetes/resources_list_events.json")
        if (apiVersion, kind) == ("cilium.io/v2", "CiliumNetworkPolicy") and namespace in ("", "shop"):
            return result("kubernetes/resources_list_ciliumnetworkpolicies.json")
        if (apiVersion, kind) == ("kargo.akuity.io/v1alpha1", "Stage") and namespace in ("", "mcgp"):
            return result("kubernetes/resources_list_stages.json")
        if (apiVersion, kind) == ("kargo.akuity.io/v1alpha1", "Freight") and namespace in ("", "mcgp"):
            return result("kubernetes/resources_list_freights.json")
        if (apiVersion, kind) == ("argoproj.io/v1alpha1", "Application") and namespace in ("", "argocd"):
            row = fixture_envelope("kubernetes/resources_get_application.json")["structuredContent"]
            return envelope_result({
                "content": [{"type": "text", "text": yaml.safe_dump([row], sort_keys=False)}],
                "structuredContent": {"items": [row]},
            })
        if (apiVersion, kind) in (("networking.k8s.io/v1", "Ingress"), ("gateway.networking.k8s.io/v1", "Gateway")):
            rows = []
            consumers_path = FIXTURES_DIR / "kubernetes/tls_consumers.yaml"
            if consumers_path.is_file():
                for row in yaml.safe_load(consumers_path.read_text(encoding="utf-8")) or []:
                    if row.get("apiVersion") == apiVersion and row.get("kind") == kind:
                        if not namespace or row.get("metadata", {}).get("namespace") == namespace:
                            rows.append(row)
            if rows:
                return envelope_result({
                    "content": [{"type": "text", "text": yaml.safe_dump(rows, sort_keys=False)}],
                    "structuredContent": {"items": rows},
                })
            return text_result("[]\n")
        for version, resource, namespace_ok, fixture in (
            ("cert-manager.io/v1", "Certificate", ("", "shop"), "kubernetes/resources_get_certificate.json"),
            ("longhorn.io/v1beta2", "Volume", ("", "longhorn-system"), "kubernetes/resources_get_volume.json"),
        ):
            if (apiVersion, kind) == (version, resource) and namespace in namespace_ok:
                # One-item list envelopes built from the get fixtures: the real
                # list shape is YAML full objects in text plus structured items.
                row = fixture_envelope(fixture)["structuredContent"]
                return envelope_result({
                    "content": [{"type": "text", "text": yaml.safe_dump([row], sort_keys=False)}],
                    "structuredContent": {"items": [row]},
                })
        return text_result("[]\n")


GRAFANA_DETAILS = {
    "checkout-high-5xx": "grafana/alerting_rules_read_checkout.json",
    "prometheus-config-reload": "grafana/alerting_rules_read_unrelated.json",
}
ALERT_STATES = {"firing", "pending", "normal", "recovering", "nodata", "error"}
MAX_RULES = 200
# One matcher: name, operator, then a double-quoted value (JSON-style escapes)
# or a bare value, which upstream v2.3.0 also accepts via its quote repair.
_MATCHER = re.compile(
    r'\s*([A-Za-z_][A-Za-z0-9_]*)\s*(=~|!~|!=|=)\s*("(?:[^"\\]|\\.)*"|[^\s,{}"]+)\s*(?:,|$)'
)


def _parse_matchers(text: str) -> list[tuple[str, str, str]]:
    """The fixture subset of Prometheus selectors: ``{a="b", c=~"d"}`` or
    ``a="b"``, with =, !=, =~ and !~; values quoted (commas allowed inside)
    or bare (``{team=shop}``). Returns (name, op, value)."""
    body = text.strip()
    if body.startswith("{") and body.endswith("}"):
        body = body[1:-1]
    out, pos = [], 0
    while body[pos:].strip():
        match = _MATCHER.match(body, pos)
        if match is None:
            raise ValueError(f"alerting_rules_read: invalid label selector {text!r}")
        value = match[3]
        if value.startswith('"'):
            value = json.loads(value)
        out.append((match[1], match[2], value))
        pos = match.end()
    return out


def _matches(labels: dict, matchers: list[tuple[str, str, str]]) -> bool:
    for name, op, value in matchers:
        actual = labels.get(name, "")
        if op == "=":
            ok = actual == value
        elif op == "!=":
            ok = actual != value
        else:
            # Prometheus regex matchers are fully anchored. Python re, not
            # Grafana's RE2: fine for the fixture patterns, not equivalent.
            ok = re.fullmatch(value, actual) is not None
            if op == "!~":
                ok = not ok
        if not ok:
            return False
    return True


def _list_rules(
    *,
    folder_uid: str,
    rule_group: str,
    rule_limit: int,
    label_selectors: list[str],
    search_folder: str,
    search_rule_name: str,
    states: list[str],
    rule_type: str,
    matchers: list[str],
) -> CallToolResult:
    """mcp-grafana v2.3.0 ``operation=list`` for Grafana-managed rules.

    Returns ``[]alertRuleSummary`` as compact JSON text: rule-level fields and
    rule labels only, no alert instances, so no ``namespace``/``pod`` instance
    labels and no ``activeAt``. An agent lists, then reads a rule with
    ``get``. Go marshals the empty (nil) slice as ``null``.
    """
    if rule_limit < 0:
        raise ValueError(f"alerting_rules_read: invalid rule_limit: {rule_limit}, must be >= 0")
    if folder_uid and search_folder:
        raise ValueError(
            "alerting_rules_read: folder_uid and search_folder are mutually exclusive"
        )
    for state in states:
        if state not in ALERT_STATES:
            raise ValueError(
                f"alerting_rules_read: invalid state {state!r}, must be one of: "
                "firing, pending, normal, recovering, nodata, error"
            )
    selectors = [_parse_matchers(s) for s in label_selectors]
    instance_matchers = [m for text in matchers for m in _parse_matchers(text)]
    rows = json.loads(fixture_text("grafana/alerting_rules_read_list.json"))
    kept = []
    for row in rows:
        detail = json.loads(fixture_text(GRAFANA_DETAILS[row["uid"]]))
        if folder_uid and row["folder_uid"] != folder_uid:
            continue
        if search_folder and search_folder.lower() not in row["folder_uid"].lower():
            continue
        if rule_group and row["rule_group"] != rule_group:
            continue
        if search_rule_name and search_rule_name.lower() not in row["title"].lower():
            continue
        if states and row["state"] not in states:
            continue
        if rule_type and detail["type"] != rule_type:
            continue
        # Instance matchers filter server-side on alert instance labels.
        if instance_matchers and not any(
            _matches(alert["labels"], instance_matchers) for alert in detail["alerts"]
        ):
            continue
        if not all(_matches(row.get("labels", {}), sel) for sel in selectors):
            continue
        kept.append(row)
    kept = kept[: min(rule_limit or MAX_RULES, MAX_RULES)]
    return text_result(json.dumps(kept or None, separators=(",", ":")))


LOKI_DATASOURCE_UID = "loki"
# mcp-grafana v2.3.0 tools/loki.go: DefaultLokiLogLimit / MaxLokiLogLimit.
LOKI_DEFAULT_LIMIT = 10
LOKI_MAX_LIMIT = 100


def _loki_rows() -> list[dict]:
    # The Loki fixture is a raw QueryLokiLogsResult payload, not a wire envelope.
    return fixture_envelope("grafana/query_loki_logs_payments.json")["data"]


def _loki_entries(logql: str) -> list[dict]:
    rows = _loki_rows()
    selectors = _parse_matchers(logql.strip().split("}", 1)[0] + "}")
    return [row for row in rows if _matches(row["labels"], selectors)]


def register_loki(mcp: FastMCP) -> None:
    """mcp-grafana v2.3.0 Loki tools (tools/loki.go), replayed from fixtures.

    query_loki_logs returns the QueryLokiLogsResult JSON ({data, metadata})
    as one text block; upstream enforces its own limit (default 10, max 100)
    and direction (default backward, newest first). The label/stats tools
    return labels and index counts only, never log lines.
    """

    def _check_datasource(uid: str) -> None:
        if uid != LOKI_DATASOURCE_UID:
            raise ValueError(f"data source not found: {uid}")

    @mcp.tool(annotations=READ_ONLY)
    def query_loki_logs(
        datasourceUid: str,
        logql: str,
        startRfc3339: str = "",
        endRfc3339: str = "",
        limit: int = 0,
        direction: str = "",
        queryType: str = "",
        stepSeconds: int = 0,
        format: str = "",
    ) -> CallToolResult:
        _read_called("query_loki_logs")
        _check_datasource(datasourceUid)
        if not logql.strip():
            raise ValueError("logql is required")
        if format.lower() not in ("", "full"):
            raise ValueError("query_loki_logs: the replay fixtures cover the full format only")
        if "count_over_time" in logql:
            # Metric query: a bounded instant sample, not log lines.
            selector = logql[logql.index("{"):logql.index("}") + 1]
            count = len(_loki_entries(selector)) if "payments" in logql else 0
            return text_result(json.dumps({"data": [{
                "labels": {}, "timestamp": endRfc3339 or "2026-11-15T10:07:00Z",
                "value": float(count),
            }]}, separators=(",", ":")))
        if queryType not in ("", "range"):
            raise ValueError("query_loki_logs: the replay fixtures cover range log queries only")
        if "payments" in logql or "checkout" in logql:
            entries = _loki_entries(logql)
        else:
            # The fixtures hold only the payments and checkout streams;
            # anything else is the real empty-result shape.
            entries: list[dict] = []
        effective = LOKI_DEFAULT_LIMIT if limit <= 0 else min(limit, LOKI_MAX_LIMIT)
        # Backward (default) returns newest first, as the real server does.
        ordered = sorted(entries, key=lambda e: e["timestamp"], reverse=(direction != "forward"))
        truncated = len(ordered) > effective
        kept = ordered[:effective]
        payload = {
            "data": kept,
            "metadata": {
                "linesReturned": len(kept),
                "maxLinesAllowed": effective,
                "resultsTruncated": truncated,
                "startTime": startRfc3339,
                "endTime": endRfc3339,
            },
        }
        return text_result(json.dumps(payload, separators=(",", ":")))

    @mcp.tool(annotations=READ_ONLY)
    def query_loki_stats(
        datasourceUid: str, logql: str, startRfc3339: str = "", endRfc3339: str = ""
    ) -> CallToolResult:
        _read_called("query_loki_stats")
        _check_datasource(datasourceUid)
        if not logql.strip():
            raise ValueError("logql is required")
        entries = _loki_entries(logql) if "payments" in logql else []
        stats = {
            "streams": len({json.dumps(e["labels"], sort_keys=True) for e in entries}),
            "chunks": len(entries),
            "entries": len(entries),
            "bytes": sum(len(e["line"].encode("utf-8")) for e in entries),
        }
        return text_result(json.dumps(stats, separators=(",", ":")))

    @mcp.tool(annotations=READ_ONLY)
    def query_loki_patterns(
        datasourceUid: str, logql: str, startRfc3339: str = "", endRfc3339: str = "", step: str = ""
    ) -> CallToolResult:
        _read_called("query_loki_patterns")
        _check_datasource(datasourceUid)
        if not logql.strip():
            raise ValueError("logql is required")
        patterns = fixture_envelope("grafana/query_loki_patterns_payments.json") if "payments" in logql else []
        return text_result(json.dumps(patterns, separators=(",", ":")))

    @mcp.tool(annotations=READ_ONLY)
    def list_loki_label_names(
        datasourceUid: str, startRfc3339: str = "", endRfc3339: str = "", matcher: str = ""
    ) -> CallToolResult:
        _read_called("list_loki_label_names")
        _check_datasource(datasourceUid)
        names = sorted({name for row in _loki_rows() for name in row["labels"]})
        return text_result(json.dumps(names, separators=(",", ":")))

    @mcp.tool(annotations=READ_ONLY)
    def list_loki_label_values(
        datasourceUid: str, labelName: str, matcher: str = "", startRfc3339: str = "", endRfc3339: str = ""
    ) -> CallToolResult:
        _read_called("list_loki_label_values")
        _check_datasource(datasourceUid)
        values = sorted({row["labels"][labelName] for row in _loki_rows() if labelName in row["labels"]})
        return text_result(json.dumps(values, separators=(",", ":")))


def register_grafana(mcp: FastMCP) -> None:
    @mcp.tool(annotations=READ_ONLY)
    def query_prometheus(
        datasourceUid: str, expr: str, startTime: str = "", endTime: str = "",
        stepSeconds: int = 0, queryType: str = "", projectName: str = "",
    ) -> CallToolResult:
        # mcp-grafana v2.3.0 (tools/prometheus.go:272) returns the JSON result
        # payload as a text block and as structured content. The replay
        # fixtures cover instant queries of the container memory series at
        # three fixed evaluation instants (selected by endTime, RFC3339);
        # anything else gets the empty result shape rather than a wrong record.
        _read_called("query_prometheus")
        if queryType not in ("", "instant"):
            raise ValueError(
                "query_prometheus: the replay fixtures cover instant queries only"
            )
        if "container_memory_working_set_bytes" not in expr:
            return text_result(json.dumps({"data": []}))
        snapshots = json.loads(fixture_text("grafana/query_prometheus_memory.json"))
        payload = snapshots.get(endTime) if endTime else (snapshots[sorted(snapshots)[-1]] if snapshots else None)
        if payload is None:
            return text_result(json.dumps({"data": []}))
        return envelope_result({
            "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
            "structuredContent": payload,
        })

    @mcp.tool(annotations=READ_ONLY)
    def alerting_rules_read(
        operation: str,
        rule_uid: str = "",
        datasource_uid: str | None = None,
        folder_uid: str = "",
        rule_group: str = "",
        rule_limit: int = 0,
        label_selectors: list[str] | None = None,
        limit_alerts: int = 0,
        search_folder: str = "",
        search_rule_name: str = "",
        states: list[str] | None = None,
        rule_type: str = "",
        matchers: list[str] | None = None,
    ) -> CallToolResult:
        # mcp-grafana v2.3.0 requires ``operation`` (list, get, versions);
        # ``get`` additionally requires ``rule_uid``. Only the fixture rules
        # are served; unknown UIDs, datasource-managed lists and ``versions``
        # are rejected rather than returning a different record.
        _read_called("alerting_rules_read")
        if operation == "list":
            if datasource_uid:
                raise ValueError(
                    f"alerting_rules_read: datasource {datasource_uid!r} not found"
                )
            # limit_alerts has no effect: list summaries carry no instances.
            return _list_rules(
                folder_uid=folder_uid,
                rule_group=rule_group,
                rule_limit=rule_limit,
                label_selectors=label_selectors or [],
                search_folder=search_folder,
                search_rule_name=search_rule_name,
                states=states or [],
                rule_type=rule_type,
                matchers=matchers or [],
            )
        if operation == "get":
            if not rule_uid or not rule_uid.strip():
                raise ValueError("rule_uid is required for operation 'get'")
            if rule_uid in GRAFANA_DETAILS:
                return envelope_result(_apply_alert_restarts(fixture_envelope(GRAFANA_DETAILS[rule_uid])))
            return text_result(
                json.dumps({"error": f"alerting_rules_read: rule {rule_uid!r} not found"})
            )
        raise ValueError(f"unsupported alerting_rules_read operation {operation!r}")


REGISTRY_REPO = "ghcr.io/demo/shop-checkout"
REGISTRY_TAG = CHECKOUT_SHA


def register_registry(mcp: FastMCP) -> None:
    """The user-run read-only registry server, replayed from its captured
    envelopes. One synthetic repository and tag; anything else is the
    bounded 404 the real server raises for an unknown reference."""

    @mcp.tool(annotations=READ_ONLY)
    def list_image_tags(repository: str, limit: int = 100) -> CallToolResult:
        _read_called("list_image_tags")
        if repository != REGISTRY_REPO:
            raise ValueError("registry read failed with status 404")
        return result("registry/list_image_tags.json")

    @mcp.tool(annotations=READ_ONLY)
    def get_image_info(repository: str, tag: str) -> CallToolResult:
        _read_called("get_image_info")
        if (repository, tag) != (REGISTRY_REPO, REGISTRY_TAG):
            raise ValueError("registry read failed with status 404")
        return result("registry/get_image_info.json")


def register_hubble(mcp: FastMCP) -> None:
    def filtered(namespace, pod, to_pod, to_namespace, verdict, since, limit):
        from datetime import datetime, timedelta

        if not namespace or not 1 <= limit <= 1000:
            raise ValueError("namespace is required and limit must be between 1 and 1000")
        durations = re.findall(r"(\d+(?:\.\d+)?)([smh])", since)
        if not durations or "".join(a + u for a, u in durations) != since:
            raise ValueError("since must be a duration, at most 24h")
        seconds = sum(float(a) * {"s": 1, "m": 60, "h": 3600}[u] for a, u in durations)
        if not 0 < seconds <= 86400 or verdict not in (None, "FORWARDED", "DROPPED", "ERROR", "AUDIT"):
            raise ValueError("invalid since or verdict")
        cutoff = datetime.fromisoformat("2026-11-15T10:12:00+00:00") - timedelta(seconds=seconds)
        rows = json.loads(fixture_text("hubble/flows_query.json"))
        return [row for row in rows if row["source"]["namespace"] == namespace
                and (not pod or row["source"]["pod"] == pod)
                and (not to_namespace or row["destination"]["namespace"] == to_namespace)
                and (not to_pod or (row["destination"]["pod"] == to_pod and row["destination"]["namespace"] == (to_namespace or namespace)))
                and (not verdict or row["verdict"] == verdict)
                and datetime.fromisoformat(row["time"].replace("Z", "+00:00")) >= cutoff][:limit]

    @mcp.tool(annotations=READ_ONLY)
    def flows_query(namespace: str, pod: str | None = None, to_pod: str | None = None,
                    to_namespace: str | None = None, verdict: str | None = None,
                    since: str = "10m", limit: int = 100) -> list[dict]:
        _read_called("flows_query")
        return filtered(namespace, pod, to_pod, to_namespace, verdict, since, limit)

    @mcp.tool(annotations=READ_ONLY)
    def flows_summary(namespace: str, pod: str | None = None, to_pod: str | None = None,
                      to_namespace: str | None = None, verdict: str | None = None,
                      since: str = "10m", limit: int = 100) -> list[dict]:
        _read_called("flows_summary")
        rows = filtered(namespace, pod, to_pod, to_namespace, verdict, since, limit)
        if not rows:
            return []
        summary = json.loads(fixture_text("hubble/flows_summary.json"))[0]
        summary.update(count=len(rows), first_seen=rows[0]["time"], last_seen=rows[-1]["time"])
        return [summary]


class CapturedTool(Tool):
    calls: list[dict]

    async def run(self, arguments: dict) -> ToolResult:
        for call in self.calls:
            # A captured call answers its exact arguments, or those plus
            # optional selectors the captured schema supports (the real
            # upstream filters by them; the capture recorded none).
            extra = {k: v for k, v in arguments.items() if k not in call["arguments"]}
            schema_props = (self.parameters or {}).get("properties", {})
            if {k: v for k, v in arguments.items() if k in call["arguments"]} != call["arguments"] or any(
                k not in schema_props for k in extra
            ):
                continue
            envelope = fixture_envelope(call["file"])
            if self.name == "pods_list_in_namespace" and _restart_entries():
                ns = str(arguments.get("namespace") or "")
                rows = yaml.safe_load(envelope["content"][0]["text"])
                if isinstance(rows, list):
                    rows = _apply_pod_restarts(rows, ns)
                    rows = _filter_pod_labels(rows, str(arguments.get("labelSelector") or ""))
                    envelope = copy.deepcopy(envelope)
                    envelope["content"][0]["text"] = yaml.safe_dump(rows, sort_keys=False)
                    structured = envelope.get("structuredContent")
                    if isinstance(structured, dict) and isinstance(structured.get("items"), list):
                        names = {(p["metadata"]["namespace"], p["metadata"]["name"]) for p in rows}
                        structured["items"] = [
                            row for row in structured["items"]
                            if isinstance(row, dict) and (row.get("Namespace"), row.get("Name")) in names
                        ]
            elif self.name == "events_list" and _restart_entries():
                ns = str(arguments.get("namespace") or "")
                text = envelope["content"][0]["text"]
                base_events = [] if text.strip().startswith("# No events found") else (yaml.safe_load(text) or [])
                events = _apply_event_restarts(base_events, ns)
                if events:
                    envelope = copy.deepcopy(envelope)
                    envelope["content"][0]["text"] = (
                        "# The following events (YAML format) were found:\n"
                        + yaml.safe_dump(events, sort_keys=False)
                    )
            elif self.name == "alerting_rules_read" and arguments.get("operation") == "get" and _restart_entries():
                envelope = _apply_alert_restarts(envelope)
            raw = CallToolResult.model_validate(envelope)
            # GitHub's modern list results can carry array structuredContent.
            result = ToolResult.model_construct(
                content=raw.content, structured_content=raw.structured_content,
                meta=raw.meta, is_error=raw.is_error,
            )
            result._raw_mcp_result = raw
            return result
        return ToolResult(content="Read not present in this frozen capture.", is_error=True)


def register_captured(mcp: FastMCP, server: str) -> None:
    capture = fixture_envelope("capture.json")
    for name, schema in capture["tools"].items():
        if name.startswith(server + "_"):
            mcp.add_tool(CapturedTool(
                name=name[len(server) + 1:], parameters=schema,
                annotations=READ_ONLY,
                calls=[call for call in capture["calls"] if call["tool"] == name],
            ))


def main() -> None:
    global FIXTURES_DIR, CUSTOM_FIXTURES, GRAFANA_DETAILS, RESTART_LOG_PATH
    parser = argparse.ArgumentParser(description="Serve bundled or explicitly selected replay fixture envelopes.")
    parser.add_argument("server", nargs="?", default="github", choices=("github", "kubernetes", "grafana", "hubble", "registry"))
    parser.add_argument("--fixtures-dir", "--fixture-dir", dest="fixtures_dir", type=Path)
    parser.add_argument("--restart-log", dest="restart_log", type=Path, default=None)
    args = parser.parse_args()
    RESTART_LOG_PATH = args.restart_log
    server = args.server
    if args.fixtures_dir is not None:
        FIXTURES_DIR = args.fixtures_dir.resolve()
        CUSTOM_FIXTURES = True
        if server == "grafana":
            GRAFANA_DETAILS = {row["uid"]: f"grafana/alerting_rules_read_{row['uid']}.json" for row in json.loads(fixture_text("grafana/alerting_rules_read_list.json"))}
    mcp = FastMCP(f"{server}-fixtures")
    if (FIXTURES_DIR / "capture.json").is_file():
        register_captured(mcp, server)
    elif server == "github":
        register_github(mcp)
        register_github_writes(mcp)
    elif server == "kubernetes":
        register_kubernetes(mcp)
        register_kubernetes_writes(mcp)
    elif server == "grafana":
        register_grafana(mcp)
        register_loki(mcp)
        register_grafana_writes(mcp)
    elif server == "hubble":
        register_hubble(mcp)
    elif server == "registry":
        register_registry(mcp)
    else:
        raise SystemExit(f"unknown fixture server: {server}")
    mcp.run(show_banner=False)


if __name__ == "__main__":
    main()