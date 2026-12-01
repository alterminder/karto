"""Tests for the read-only post-action health check tool (``action_check``)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastmcp import Client
from fastmcp.exceptions import ToolError

from karto.action_check import (
    ACTION_CHECK_ARGS_ERROR,
    ACTION_CHECK_REFUSALS,
    NO_RESTART_TARGET,
    NO_SCOPE,
    STALE_SCOPE,
)
from karto.config import build_runtime
from karto.handoff_bundle import verify_bundle
from karto.incidents import list_incidents, read_incident

ROOT = Path(__file__).resolve().parents[1]
ALERT = "CheckoutHigh5xx/shop/checkout-7f9c"
RULE_UID = "checkout-high-5xx"
TOKEN = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"

INCIDENT_CALLS = [
    ("github_pull_request_read", {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42}),
    ("github_list_commits", {"owner": "demo", "repo": "shop"}),
    ("kubernetes_pods_list", {}),
    ("grafana_alerting_rules_read", {"operation": "get", "rule_uid": RULE_UID}),
]
ALERT_PATH_ARGS = {"start": f"Alert:{ALERT}", "end_type": "PullRequest", "question": "Why is checkout failing?"}
POD_PATH_ARGS = {"start": "Pod:shop/checkout-7f9c", "end_type": "PullRequest", "question": "Which PR built checkout?"}


def _config(tmp_path: Path, *, restart_log: Path | None = None, include_grafana: bool = True) -> Path:
    data = yaml.safe_load((ROOT / "proxy.yaml").read_text(encoding="utf-8"))
    data["mappings"] = str(ROOT / "mappings")
    data["evidence_root"] = str(tmp_path / "evidence")
    data["repository"] = "demo/shop"
    if not include_grafana:
        data["upstreams"].pop("grafana", None)
    for name, upstream in data["upstreams"].items():
        upstream["env"] = list(upstream.get("env") or []) + [
            "KARTO_STUB_WRITE_LOG",
            "KARTO_STUB_CALL_LOG",
        ]
        if restart_log is not None and name in ("kubernetes", "grafana"):
            upstream["command"] = list(upstream["command"]) + ["--restart-log", str(restart_log)]
    path = tmp_path / "proxy.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    calls = tmp_path / "calls.log"
    writes = tmp_path / "writes.log"
    monkeypatch.setenv("KARTO_STUB_CALL_LOG", str(calls))
    monkeypatch.setenv("KARTO_STUB_WRITE_LOG", str(writes))
    return calls, writes


def _read(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").split() if path.exists() else []


def _write_restart(
    path: Path,
    *,
    mode: str = "pass",
    deleted_at: str,
    name: str = "checkout-7f9c",
    namespace: str = "shop",
    **knobs: Any,
) -> None:
    entry = {"namespace": namespace, "name": name, "deleted_at": deleted_at, "mode": mode}
    entry.update({key: value for key, value in knobs.items() if value is not None})
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def _set_restarts(path: Path, entries: list[dict[str, Any]]) -> None:
    """Replace the whole stub restart log, so each scenario starts clean.

    The stubs re-read this file per call, which lets one runtime play several
    post-action scenarios back to back.
    """
    with path.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")


def _run(runtime, fn):
    async def scenario():
        async with Client(runtime.proxy) as client:
            return await fn(client)

    return asyncio.run(scenario())


async def _freeze_alert_path(client, *, with_bundle: bool = True) -> tuple[dict, dict | None]:
    for name, args in INCIDENT_CALLS:
        await client.call_tool(name, args)
    ans = (await client.call_tool("graph_path", ALERT_PATH_ARGS)).structured_content
    assert ans["found"] is True
    scope = (await client.call_tool("fix_scope", {})).structured_content
    bundle = None
    if with_bundle:
        bundle = (await client.call_tool("handoff_bundle", {"proposal": "Restart checkout pod"})).structured_content
    return scope, bundle


# -- pass, fail, unknown cases ----------------------------------------------


def test_action_check_pass_writes_digest_protected_ledger_and_handoff(tmp_path, monkeypatch):
    calls, writes = _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            scope, bundle = await _freeze_alert_path(client, with_bundle=True)
            bundle_dir = Path(bundle["bundle_dir"])
            _, _, _, digest_before = verify_bundle(bundle_dir)

            action_dt = datetime.now(UTC)
            action_time = action_dt.isoformat().replace("+00:00", "Z")
            _write_restart(restart_log, mode="pass", deleted_at=action_time)

            res = (await client.call_tool("action_check", {"scope_id": scope["scope_id"], "action_time": action_time})).structured_content
            return scope, bundle_dir, digest_before, res

        scope, bundle_dir, digest_before, res = _run(runtime, scenario)
    finally:
        runtime.close()

    assert res["overall"] == "pass"
    assert res["attempts"] == 1
    assert res["scope_id"] == scope["scope_id"]
    assert res["new_pod"] == "shop/checkout-7f9c-r1"
    assert res["handoff_updated"] is True
    by_name = {c["name"]: c for c in res["checks"]}
    assert set(by_name) == {
        "new_pod_exists",
        "containers_ready",
        "restart_count",
        "no_failure_events",
        "alert_state:checkout-high-5xx",
    }
    for check in res["checks"]:
        assert check["result"] == "pass", check
        assert check["receipts"], check
        receipt = check["receipts"][0]
        assert receipt["tool"] and receipt["call_id"]
    assert by_name["new_pod_exists"]["receipts"][0]["source_time"] is not None
    assert by_name["alert_state:checkout-high-5xx"]["receipts"][0]["source_time"] is not None

    # No writes ever reached an upstream.
    assert _read(writes) == []

    # Digest-protected ledger file and policy.jsonl record.
    ledger_dir = Path(runtime.ledger.directory)
    check_file = ledger_dir / res["check_file"]
    assert check_file.is_file()
    assert hashlib.sha256(check_file.read_bytes()).hexdigest() == res["check_sha256"]
    policy_records = [
        json.loads(line)
        for line in (ledger_dir / "policy.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    recorded = [r for r in policy_records if r.get("record") == "action_check"]
    assert len(recorded) == 1
    assert recorded[0]["overall"] == "pass"
    assert recorded[0]["check_sha256"] == res["check_sha256"]

    # Handoff folder mirrored the check without breaking manifest.json or bundle_digest.
    _, _, _, digest_after = verify_bundle(bundle_dir)
    assert digest_after == digest_before
    handoff_copy = bundle_dir / res["check_file"]
    assert handoff_copy.is_file()
    assert hashlib.sha256(handoff_copy.read_bytes()).hexdigest() == res["check_sha256"]
    handoff_lines = [
        json.loads(line)
        for line in (bundle_dir / "action_checks.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(handoff_lines) == 1 and handoff_lines[0]["check_sha256"] == res["check_sha256"]

    # Incident reader surfaces verified post-action checks and detects tampering.
    listing = list_incidents(tmp_path / "evidence")["incidents"]
    assert listing[0]["action_checks"][0]["overall"] == "pass"
    assert listing[0]["action_checks"][0]["verification"] == "verified"
    detail = read_incident(tmp_path / "evidence", runtime.run_id)
    assert detail["action_checks"][0]["verification"] == "verified"

    check_file.write_bytes(check_file.read_bytes() + b"tampered")
    tampered = read_incident(tmp_path / "evidence", runtime.run_id)
    assert tampered["action_checks"][0]["verification"] == "unverified"
    assert any("digest mismatch" in note for note in tampered["notes"])


def test_action_check_fail_crashloop_reports_plainly_and_never_retries(tmp_path, monkeypatch):
    _, writes = _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            scope, _ = await _freeze_alert_path(client, with_bundle=False)
            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            _write_restart(restart_log, mode="crashloop", deleted_at=action_time)
            return (await client.call_tool("action_check", {"action_time": action_time})).structured_content

        res = _run(runtime, scenario)
    finally:
        runtime.close()

    assert res["overall"] == "fail"
    assert res["handoff_updated"] is False
    assert not (Path(runtime.ledger.directory) / "handoff").exists()
    by_name = {c["name"]: c for c in res["checks"]}
    assert by_name["new_pod_exists"]["result"] == "pass"
    assert by_name["containers_ready"]["result"] == "fail"
    assert "CrashLoopBackOff" in by_name["containers_ready"]["detail"]
    assert by_name["restart_count"]["result"] == "fail"
    assert by_name["no_failure_events"]["result"] == "fail"
    assert "BackOff" in by_name["no_failure_events"]["detail"]
    assert by_name["alert_state:checkout-high-5xx"]["result"] == "fail"
    assert "Do not retry" in res["guidance"]
    assert _read(writes) == []


def test_action_check_unknown_when_no_new_pod_yet(tmp_path, monkeypatch):
    _, writes = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            # Pod-only path (no Alert) so we isolate "no new pod yet" -> overall unknown.
            for name, args in INCIDENT_CALLS[:3]:
                await client.call_tool(name, args)
            ans = (await client.call_tool("graph_path", POD_PATH_ARGS)).structured_content
            assert ans["found"] is True
            await client.call_tool("fix_scope", {})
            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            return (await client.call_tool("action_check", {"action_time": action_time})).structured_content

        res = _run(runtime, scenario)
    finally:
        runtime.close()

    assert res["overall"] == "unknown"
    assert res["new_pod"] is None
    assert all(c["result"] == "unknown" for c in res["checks"])
    assert _read(writes) == []


def test_action_check_unknown_when_grafana_unavailable(tmp_path, monkeypatch):
    _, writes = _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    # Build a runtime without the grafana upstream, seeding an Alert on the frozen path.
    runtime = build_runtime(
        _config(tmp_path, restart_log=restart_log, include_grafana=False),
        evidence_root=tmp_path / "evidence",
    )
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            for name, args in INCIDENT_CALLS[:3]:
                await client.call_tool(name, args)
            # Seed the Alert node in the graph as if Grafana responded earlier
            # during investigation, before becoming unavailable at check time.
            runtime.graph.upsert_node(
                "Alert",
                ALERT,
                {"name": "CheckoutHigh5xx", "namespace": "shop", "pod": "checkout-7f9c", "rule_uid": RULE_UID, "state": "firing"},
            )
            runtime.graph.upsert_edge("Alert", ALERT, "Pod", "shop/checkout-7f9c", "FIRES_ON", "c-alert")
            ans = (await client.call_tool("graph_path", ALERT_PATH_ARGS)).structured_content
            assert ans["found"] is True
            await client.call_tool("fix_scope", {})

            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            _write_restart(restart_log, mode="pass", deleted_at=action_time)
            return (await client.call_tool("action_check", {"action_time": action_time})).structured_content

        res = _run(runtime, scenario)
    finally:
        runtime.close()

    by_name = {c["name"]: c for c in res["checks"]}
    assert by_name["new_pod_exists"]["result"] == "pass"
    assert by_name["containers_ready"]["result"] == "pass"
    assert by_name["restart_count"]["result"] == "pass"
    assert by_name["no_failure_events"]["result"] == "pass"
    assert by_name["alert_state:checkout-high-5xx"]["result"] == "unknown"
    assert res["overall"] == "unknown"
    assert _read(writes) == []


def test_action_check_bounded_settle_wait_transitions_from_unknown_to_pass(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = (0.005, 0.005)
    try:
        async def scenario(client):
            for name, args in INCIDENT_CALLS[:3]:
                await client.call_tool(name, args)
            await client.call_tool("graph_path", POD_PATH_ARGS)
            await client.call_tool("fix_scope", {})
            action_time = (datetime.now(UTC) - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")

            seen = 0
            orig_eval = runtime.action_check._evaluate_once

            async def delayed_eval(*args, **kwargs):
                nonlocal seen
                seen += 1
                res = await orig_eval(*args, **kwargs)
                if seen == 1:
                    _write_restart(restart_log, mode="pass", deleted_at=action_time)
                return res

            runtime.action_check._evaluate_once = delayed_eval
            return (await client.call_tool("action_check", {"action_time": action_time})).structured_content

        res = _run(runtime, scenario)
    finally:
        runtime.close()

    assert res["overall"] == "pass"
    assert res["attempts"] == 2


# -- scope boundaries & refusals --------------------------------------------


def test_action_check_refusals_and_out_of_scope_namespace_reads(tmp_path, monkeypatch):
    calls, writes = _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            # 1. No active scope -> refused.
            with pytest.raises(ToolError) as no_scope:
                await client.call_tool("action_check", {})
            assert str(no_scope.value) == ACTION_CHECK_REFUSALS[NO_SCOPE]

            scope, _ = await _freeze_alert_path(client, with_bundle=False)

            # 2. Wrong scope_id -> refused without echoing secret-shaped input.
            with pytest.raises(ToolError) as stale:
                await client.call_tool("action_check", {"scope_id": TOKEN})
            assert str(stale.value) == ACTION_CHECK_REFUSALS[STALE_SCOPE]
            assert TOKEN not in str(stale.value)

            # 3. Bad action_time -> fixed args error, no echo.
            for bad_time in ("not-a-date", "2026-11-22T09:00:00", TOKEN):
                with pytest.raises(ToolError) as bad:
                    await client.call_tool("action_check", {"action_time": bad_time})
                assert str(bad.value) == ACTION_CHECK_ARGS_ERROR
                assert TOKEN not in str(bad.value)

            # 4. Out-of-scope namespace reads and unbound args are refused.
            before = _read(calls)
            for tool_name, args in [
                ("kubernetes_pods_list_in_namespace", {"namespace": "staging"}),
                ("kubernetes_pods_list_in_namespace", {"namespace": "kube-system"}),
                ("kubernetes_pods_list_in_namespace", {"namespace": "shop", "context": "other"}),
                ("kubernetes_events_list", {"namespace": "staging"}),
                ("kubernetes_events_list", {"namespace": "shop", "fieldSelector": "involvedObject.name=other"}),
                ("kubernetes_pods_list", {}),
                ("kubernetes_pods_delete", {"namespace": "shop", "name": "checkout-7f9c"}),
            ]:
                result = await client.call_tool(tool_name, args, raise_on_error=False)
                assert result.is_error and "outside the active fix scope" in result.content[0].text
            assert _read(calls) == before
            assert _read(writes) == []
            return scope

        _run(runtime, scenario)
    finally:
        runtime.close()


def test_action_check_refuses_scope_without_deployment_restart_target(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    runtime = build_runtime(_config(tmp_path), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            await client.call_tool("github_pull_request_read", {"method": "get", "owner": "demo", "repo": "shop", "pullNumber": 42})
            await client.call_tool("github_list_commits", {"owner": "demo", "repo": "shop"})
            ans = (await client.call_tool("graph_path", {"start": "PullRequest:42", "end_type": "Commit"})).structured_content
            assert ans["found"] is True
            scope = (await client.call_tool("fix_scope", {})).structured_content
            # Without a Deployment restart target, pods_list_in_namespace/events_list are NOT allowed.
            allowed_tools = {entry["tool"] for entry in scope["allowed_reads"]}
            assert "pods_list_in_namespace" not in allowed_tools
            assert "events_list" not in allowed_tools
            with pytest.raises(ToolError) as err:
                await client.call_tool("action_check", {})
            assert str(err.value) == ACTION_CHECK_REFUSALS[NO_RESTART_TARGET]

        _run(runtime, scenario)
    finally:
        runtime.close()


def test_action_check_never_follows_symlinked_handoff_dir(tmp_path, monkeypatch):
    _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        async def scenario(client):
            scope, _ = await _freeze_alert_path(client, with_bundle=False)
            handoff_root = Path(runtime.ledger.directory) / "handoff"
            handoff_root.mkdir(parents=True, exist_ok=True)
            (handoff_root / scope["scope_id"]).symlink_to(outside, target_is_directory=True)
            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            _write_restart(restart_log, mode="pass", deleted_at=action_time)
            return (await client.call_tool("action_check", {"action_time": action_time})).structured_content

        res = _run(runtime, scenario)
    finally:
        runtime.close()

    assert res["overall"] == "pass"
    assert res["handoff_updated"] is False
    assert list(outside.iterdir()) == []


def test_upstream_tool_named_action_check_is_refused():
    from karto.policy import NAME_COLLISION, RESERVED_TOOL_NAMES

    assert "action_check" in RESERVED_TOOL_NAMES
    from test_policy import call, guard_for, tool

    guard, refused = guard_for([tool("github_action_check")])
    _, message, forwarded = call(guard, "github_action_check")
    assert forwarded == []
    assert "has the name of one of the proxy's own tools" in message
    assert refused[-1].reason == NAME_COLLISION


def test_eval_helpers_treat_missing_data_as_unknown_and_ignore_pre_action_events():
    from karto.action_check import (
        _eval_alert,
        _eval_containers,
        _eval_events,
        _parse_events,
    )

    action_dt = datetime(2026, 11, 15, 10, 8, 0, tzinfo=UTC)
    # Pre-action OOMKilling event on the pod is ignored; post-action BackOff fails.
    pre_event = {
        "Namespace": "shop",
        "Timestamp": "2026-11-15 10:06:00 +0000 UTC",
        "Reason": "OOMKilling",
        "InvolvedObject": {"Kind": "Pod", "Name": "checkout-7f9c-r1"},
        "Message": "OOMKilled",
    }
    ok_res = _eval_events([pre_event], "shop", "checkout-7f9c-r1", action_dt, "kubernetes", "c1", None)
    assert ok_res["result"] == "pass"

    post_event = {**pre_event, "Timestamp": "2026-11-15 10:08:05 +0000 UTC"}
    fail_res = _eval_events([post_event], "shop", "checkout-7f9c-r1", action_dt, "kubernetes", "c2", None)
    assert fail_res["result"] == "fail"

    # Missing containerStatuses or missing ready/restartCount -> unknown, never pass.
    ready, restarts, settling = _eval_containers(
        {"metadata": {"name": "p"}, "spec": {"containers": [{"name": "c"}]}, "status": {"phase": "Pending"}},
        "kubernetes", "c3", None,
    )
    assert ready["result"] == "unknown" and restarts["result"] == "unknown" and settling is True

    # A native sidecar (restartPolicy: Always initContainer) in CrashLoopBackOff
    # fails both checks even when the application container is healthy; the
    # sidecar is named, and a completed one-shot init container is not required
    # to stay Ready.
    sidecar_pod = {
        "metadata": {"name": "p"},
        "spec": {
            "containers": [{"name": "app"}],
            "initContainers": [{"name": "proxy", "restartPolicy": "Always"}],
        },
        "status": {
            "phase": "Running",
            "containerStatuses": [{"name": "app", "ready": True, "restartCount": 0}],
            "initContainerStatuses": [
                {"name": "proxy", "ready": False, "restartCount": 4,
                 "state": {"waiting": {"reason": "CrashLoopBackOff"}}}
            ],
        },
    }
    ready, restarts, _ = _eval_containers(sidecar_pod, "kubernetes", "c8", None)
    assert ready["result"] == "fail" and "proxy: CrashLoopBackOff" in ready["detail"]
    assert restarts["result"] == "fail" and "proxy=4" in restarts["detail"]

    missing_sidecar = {
        "metadata": {"name": "p"},
        "spec": {
            "containers": [{"name": "app"}],
            "initContainers": [{"name": "proxy", "restartPolicy": "Always"}],
        },
        "status": {
            "phase": "Running",
            "containerStatuses": [{"name": "app", "ready": True, "restartCount": 0}],
        },
    }
    ready, restarts, settling = _eval_containers(missing_sidecar, "kubernetes", "c9", None)
    assert ready["result"] == "unknown" and restarts["result"] == "unknown" and settling is True

    one_shot_pod = {
        "metadata": {"name": "p"},
        "spec": {"containers": [{"name": "app"}], "initContainers": [{"name": "init"}]},
        "status": {
            "phase": "Running",
            "containerStatuses": [{"name": "app", "ready": True, "restartCount": 0}],
            "initContainerStatuses": [
                {"name": "init", "ready": False, "restartCount": 0,
                 "state": {"terminated": {"exitCode": 0, "reason": "Completed"}}}
            ],
        },
    }
    ready, restarts, _ = _eval_containers(one_shot_pod, "kubernetes", "c10", None)
    assert ready["result"] == "pass" and restarts["result"] == "pass"

    # Alert missing state or health=error -> unknown; pending -> unknown + settling.
    node = {"key": "A/shop/p", "rule_uid": "r1", "name": "A", "namespace": "shop", "pod": "p"}
    c_missing, _ = _eval_alert(node, {"uid": "r1"}, "grafana", "c4", None, action_dt)
    assert c_missing["result"] == "unknown"
    c_err, _ = _eval_alert(node, {"uid": "r1", "state": "normal", "health": "error"}, "grafana", "c5", None, action_dt)
    assert c_err["result"] == "unknown"
    c_pend, pend_settle = _eval_alert(node, {"uid": "r1", "state": "pending", "health": "ok"}, "grafana", "c6", None, action_dt)
    assert c_pend["result"] == "unknown" and pend_settle is True
    # Normal is a pass only once Grafana evaluated the rule at or after the action.
    c_norm, _ = _eval_alert(
        node, {"uid": "r1", "state": "normal", "health": "ok", "last_evaluation": "2026-11-15T10:09:00Z"},
        "grafana", "c7", None, action_dt,
    )
    assert c_norm["result"] == "pass"
    c_stale, stale_settle = _eval_alert(
        node, {"uid": "r1", "state": "normal", "health": "ok", "last_evaluation": "2026-11-01T00:00:00Z"},
        "grafana", "c11", None, action_dt,
    )
    assert c_stale["result"] == "unknown" and stale_settle is True
    assert "before the action" in c_stale["detail"]
    c_no_time, _ = _eval_alert(node, {"uid": "r1", "state": "normal", "health": "ok"}, "grafana", "c12", None, action_dt)
    assert c_no_time["result"] == "unknown" and "no evaluation time" in c_no_time["detail"]
    # A firing rule fails immediately, whatever its evaluation time says.
    c_firing, _ = _eval_alert(
        node, {"uid": "r1", "state": "firing", "health": "ok", "last_evaluation": "2026-11-01T00:00:00Z"},
        "grafana", "c13", None, action_dt,
    )
    assert c_firing["result"] == "fail"

    # Only a decoded, complete answer is an empty Event set: missing, null or
    # malformed bodies parse as None, which the evaluator reports as unknown.
    class _Res:
        is_error = False

        def __init__(self, content):
            self.content = content
            self.structured_content = None

    def _text(text: str):
        from types import SimpleNamespace

        return _Res([SimpleNamespace(type="text", text=text)])

    assert _parse_events(_text("# No events found")) == []
    assert _parse_events(None) is None
    for malformed in ("", "null", "[", "---\n{", "# upstream unavailable", "not-yaml: ["):
        assert _parse_events(_text(malformed)) is None, malformed
    assert _eval_events(None, "shop", "checkout-7f9c-r1", action_dt, "kubernetes", "c14", None)["result"] == "unknown"


# -- PR #94 review regressions ----------------------------------------------


async def _refused(client, tool: str, args: dict[str, Any]) -> bool:
    """True when the public tool path refuses the read as out of scope."""
    result = await client.call_tool(tool, args, raise_on_error=False)
    return result.is_error and "outside the active fix scope" in result.content[0].text


DISCOVERY_CALLS = [
    ("kubernetes_pods_list_in_namespace", {"namespace": "shop"}),
    ("kubernetes_events_list", {"namespace": "shop"}),
    ("kubernetes_events_list", {"namespace": "shop", "fieldSelector": "involvedObject.name=checkout-7f9c"}),
]


def test_finding1_namespace_discovery_reads_are_checker_only(tmp_path, monkeypatch):
    """The namespace-wide Pod and Event lists exist for the checker only.

    Granting them to the agent for the whole scope turned every ordinary read
    into cluster discovery, so the agent could enumerate a namespace it never
    walked. They must stay refused on the public path before and after a check.
    """
    calls, writes = _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    discovery_tools = {"pods_list_in_namespace", "events_list"}
    try:
        async def scenario(client):
            scope, _ = await _freeze_alert_path(client, with_bundle=False)
            frozen = {entry["tool"] for entry in scope["allowed_reads"]}
            refused_before = [name for name, args in DISCOVERY_CALLS if await _refused(client, name, args)]

            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            _set_restarts(restart_log, [{"namespace": "shop", "name": "checkout-7f9c", "deleted_at": action_time, "mode": "pass"}])
            reads_before = len(_read(calls))
            res = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            at_check_end = _read(calls)
            check_reads = at_check_end[reads_before:]

            refused_after = [name for name, args in DISCOVERY_CALLS if await _refused(client, name, args)]
            return frozen, refused_before, res, check_reads, refused_after, at_check_end, _read(calls)

        frozen, refused_before, res, check_reads, refused_after, at_check_end, after_refusals = _run(runtime, scenario)
    finally:
        runtime.close()

    # The frozen scope publishes no namespace-wide discovery to the agent.
    assert frozen.isdisjoint(discovery_tools)
    assert res["overall"] == "pass"
    assert res["new_pod"] == "shop/checkout-7f9c-r1"

    # Only the checker makes those reads: one Pod list and one namespace-scoped
    # Event list for the Pod it discovered, and nothing else.
    assert check_reads == ["pods_list_in_namespace", "events_list", "alerting_rules_read"]
    expected_refusals = [name for name, _ in DISCOVERY_CALLS]
    assert refused_before == refused_after == expected_refusals
    assert after_refusals == at_check_end  # refusals reached no upstream
    assert _read(writes) == []


def test_finding2_malformed_events_are_unknown_not_an_empty_list(tmp_path, monkeypatch):
    """A healthy Pod plus an unreadable Event answer is unknown, never a pass.

    An empty body, a null, or a truncated document used to decode as "no
    events", which read as evidence that nothing had gone wrong.
    """
    _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    bodies = ["# No events found", "", "null", "[", "---\n{", "# upstream unavailable"]
    try:
        async def scenario(client):
            await _freeze_alert_path(client, with_bundle=False)
            out: dict[str, dict] = {}
            for body in bodies:
                action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                _set_restarts(
                    restart_log,
                    [{
                        "namespace": "shop",
                        "name": "checkout-7f9c",
                        "deleted_at": action_time,
                        "mode": "pass",
                        "events_text": body,
                    }],
                )
                out[body] = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            return out

        results = _run(runtime, scenario)
    finally:
        runtime.close()

    by_name = {c["name"]: c for c in results["# No events found"]["checks"]}
    assert by_name["new_pod_exists"]["result"] == "pass"
    assert by_name["no_failure_events"]["result"] == "pass"
    assert results["# No events found"]["overall"] == "pass"

    for body in bodies[1:]:
        checks = {c["name"]: c for c in results[body]["checks"]}
        # The Pod really is healthy; only the Event evidence is missing.
        assert checks["new_pod_exists"]["result"] == "pass", body
        assert checks["containers_ready"]["result"] == "pass", body
        assert checks["no_failure_events"]["result"] == "unknown", body
        assert results[body]["overall"] == "unknown", body


def test_finding3_action_time_is_required_and_pre_action_pods_never_count(tmp_path, monkeypatch):
    """Without a real action time nothing is read, and an older Pod is not the replacement.

    Defaulting the action time to the scope freeze made a Pod that already
    existed before the restart the evidence of recovery.
    """
    calls, writes = _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            # A Pod-only path keeps the Alert out of the check, so the result
            # says only what the Pod evidence supports.
            for name, args in INCIDENT_CALLS[:3]:
                await client.call_tool(name, args)
            ans = (await client.call_tool("graph_path", POD_PATH_ARGS)).structured_content
            assert ans["found"] is True
            scope = (await client.call_tool("fix_scope", {})).structured_content
            action_dt = datetime.now(UTC)
            action_time = action_dt.isoformat().replace("+00:00", "Z")
            # The replacement is still pending; a sibling of the same
            # Deployment exists and predates the action by five minutes.
            _set_restarts(
                restart_log,
                [{
                    "namespace": "shop",
                    "name": "checkout-7f9c",
                    "deleted_at": action_time,
                    "mode": "pending",
                    "sibling_created_at": (action_dt - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                }],
            )

            reads_before = len(_read(calls))
            missing = (await client.call_tool("action_check", {"scope_id": scope["scope_id"]})).structured_content
            missing_reads = _read(calls)[reads_before:]
            explicit = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            return missing, missing_reads, explicit, action_time, _read(calls)[reads_before:]

        missing, missing_reads, explicit, action_time, check_reads = _run(runtime, scenario)
    finally:
        runtime.close()

    # No action time: one unknown check, and zero reads attempted.
    assert [c["name"] for c in missing["checks"]] == ["action_time"]
    assert missing["checks"][0]["result"] == "unknown"
    assert "Nothing was read" in missing["checks"][0]["detail"]
    assert missing["overall"] == "unknown"
    assert missing["action_time"] is None
    assert missing["attempts"] == 0
    assert missing_reads == []

    # With the action time: the pre-action sibling is not the new Pod.
    assert explicit["new_pod"] is None
    assert explicit["overall"] == "unknown"
    assert explicit["action_time"] == action_time
    by_name = {c["name"]: c for c in explicit["checks"]}
    assert by_name["new_pod_exists"]["result"] == "unknown"
    assert "created after" in by_name["new_pod_exists"]["detail"]
    assert check_reads == ["pods_list_in_namespace"]
    assert _read(writes) == []


def test_finding4_edited_policy_summary_shows_verified_payload_values(tmp_path, monkeypatch):
    """Editing only the ledger summary cannot put unchecked words on screen.

    The protected file and its digest still matched, so the record stayed
    digest-valid, but what the reader renders must come from those bytes.
    """
    _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            await _freeze_alert_path(client, with_bundle=False)
            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            _set_restarts(restart_log, [{"namespace": "shop", "name": "checkout-7f9c", "deleted_at": action_time, "mode": "pass"}])
            res = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            return res

        res = _run(runtime, scenario)

        assert res["overall"] == "pass"
        policy_path = Path(runtime.ledger.directory) / "policy.jsonl"
        lines = policy_path.read_text(encoding="utf-8").splitlines()
        tampered = []
        for line in lines:
            record = json.loads(line)
            if record.get("record") == "action_check":
                record["overall"] = "fail"
                record["new_pod"] = "shop/someotherpod"
                line = json.dumps(record, sort_keys=True)
            tampered.append(line)
        policy_path.write_text("\n".join(tampered) + "\n", encoding="utf-8")
    finally:
        runtime.close()

    listing = list_incidents(tmp_path / "evidence")["incidents"]
    recorded = listing[0]["action_checks"][0]
    assert recorded["verification"] == "modified"
    # The values shown are the verified payload's, not the edited summary's.
    assert recorded["overall"] == "pass"
    assert recorded["new_pod"] == "shop/checkout-7f9c-r1"

    detail = read_incident(tmp_path / "evidence", runtime.run_id)
    assert detail["action_checks"][0]["verification"] == "modified"
    assert detail["action_checks"][0]["overall"] == "pass"
    assert any("does not match the verified payload" in note for note in detail["notes"])


def test_finding5_native_sidecar_crashloop_is_not_a_pass(tmp_path, monkeypatch):
    """A restartable init container (native sidecar) gates readiness too.

    Only ``status.containerStatuses`` was checked, so a Pod whose sidecar was in
    CrashLoopBackOff was reported healthy, while a completed one-shot init
    container -- which Kubernetes reports ``ready: false`` -- would have failed.
    """
    _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            await _freeze_alert_path(client, with_bundle=False)
            out: dict[str, dict] = {}
            for label, knobs in (
                ("sidecar_crashloop", {"sidecar": "crashloop"}),
                ("one_shot", {"one_shot": True}),
            ):
                action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                entry = {"namespace": "shop", "name": "checkout-7f9c", "deleted_at": action_time, "mode": "pass"}
                entry.update({key: value for key, value in knobs.items() if value})
                _set_restarts(restart_log, [entry])
                out[label] = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            return out

        results = _run(runtime, scenario)
    finally:
        runtime.close()

    crashing = {c["name"]: c for c in results["sidecar_crashloop"]["checks"]}
    assert crashing["new_pod_exists"]["result"] == "pass"
    assert crashing["containers_ready"]["result"] == "fail"
    assert "proxy-sidecar" in crashing["containers_ready"]["detail"]
    assert crashing["restart_count"]["result"] == "fail"
    assert "proxy-sidecar=4" in crashing["restart_count"]["detail"]
    assert results["sidecar_crashloop"]["overall"] == "fail"

    # A completed one-shot init container stays a pass.
    one_shot = {c["name"]: c for c in results["one_shot"]["checks"]}
    assert one_shot["containers_ready"]["result"] == "pass"
    assert one_shot["restart_count"]["result"] == "pass"
    assert "all 1 container(s)" in one_shot["containers_ready"]["detail"]
    assert results["one_shot"]["overall"] == "pass"


def test_finding6_stale_normal_alert_is_unknown(tmp_path, monkeypatch):
    """A normal alert state only proves recovery once Grafana re-evaluated it.

    Right after a restart the rule may still show the evaluation that predates
    the action; that is the absence of evidence, not evidence of recovery.
    """
    _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            await _freeze_alert_path(client, with_bundle=False)
            out: dict[str, dict] = {}
            for label, evaluation_offset in (("stale", -timedelta(days=1)), ("fresh", timedelta(seconds=10))):
                action_dt = datetime.now(UTC)
                action_time = action_dt.isoformat().replace("+00:00", "Z")
                _set_restarts(
                    restart_log,
                    [{
                        "namespace": "shop",
                        "name": "checkout-7f9c",
                        "deleted_at": action_time,
                        "mode": "pass",
                        "alert_state": "normal",
                        "alert_health": "ok",
                        "alert_last_evaluation": (action_dt + evaluation_offset)
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }],
                )
                out[label] = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            return out

        results = _run(runtime, scenario)
    finally:
        runtime.close()

    stale = {c["name"]: c for c in results["stale"]["checks"]}
    assert stale["new_pod_exists"]["result"] == "pass"
    assert stale[f"alert_state:{RULE_UID}"]["result"] == "unknown"
    assert "before the action" in stale[f"alert_state:{RULE_UID}"]["detail"]
    assert results["stale"]["overall"] == "unknown"

    fresh = {c["name"]: c for c in results["fresh"]["checks"]}
    assert fresh[f"alert_state:{RULE_UID}"]["result"] == "pass"
    assert results["fresh"]["overall"] == "pass"


def test_finding7_scope_ending_mid_check_stops_reading(tmp_path, monkeypatch):
    """When the frozen scope ends during a check, the check is unknown, not pass.

    The settle loop reads for as long as 45 seconds; without re-binding each
    read to the live scope, the later reads ran with no scope at all.
    """
    calls, writes = _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            scope, _ = await _freeze_alert_path(client, with_bundle=False)
            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            _set_restarts(restart_log, [{"namespace": "shop", "name": "checkout-7f9c", "deleted_at": action_time, "mode": "pass"}])

            orig_call = runtime.action_check._call_upstream

            async def end_after_events(check_scope, server, bare_tool, args, **kwargs):
                result = await orig_call(check_scope, server, bare_tool, args, **kwargs)
                if bare_tool == "events_list":
                    # The operator ends (or expires) the scope between reads.
                    runtime.fix_scope.end("operator_closed_scope")
                return result

            runtime.action_check._call_upstream = end_after_events
            reads_before = len(_read(calls))
            res = (await client.call_tool("action_check", {"scope_id": scope["scope_id"], "action_time": action_time})).structured_content
            return reads_before, res

        reads_before, res = _run(runtime, scenario)
    finally:
        runtime.close()

    assert res["overall"] == "unknown"
    assert [c["name"] for c in res["checks"]] == ["scope_active"]
    assert res["checks"][0]["result"] == "unknown"
    assert "operator_closed_scope" in res["checks"][0]["detail"]
    assert res["checks"][0]["receipts"] == []
    # The check stopped at the scope boundary: the alert read never happened.
    assert _read(calls)[reads_before:] == ["pods_list_in_namespace", "events_list"]
    assert _read(writes) == []


def _discovery_sample_keys(runtime) -> set[str]:
    """Pod keys published in discovery samples (YAML text and compact table)."""
    keys: set[str] = set()
    for sample in runtime.recent_results:
        if sample.get("tool") != "pods_list_in_namespace":
            continue
        for payload in (sample.get("result"), sample.get("text")):
            if isinstance(payload, str):
                try:
                    payload = yaml.safe_load(payload)
                except yaml.YAMLError:
                    continue
            rows = payload if isinstance(payload, list) else (payload or {}).get("items") if isinstance(payload, dict) else None
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                meta = row.get("metadata")
                if isinstance(meta, dict):
                    keys.add(f"{meta.get('namespace')}/{meta.get('name')}")
                elif row.get("Namespace") and row.get("Name"):
                    keys.add(f"{row['Namespace']}/{row['Name']}")
    return keys


def _hostile_discovery(runtime, monkeypatch, upstream_rows: list[dict], restart_log: Path) -> None:
    """Feed the checker a discovery response the selector cannot narrow.

    The stub normally applies ``labelSelector`` upstream, which would hide the
    publication boundary from this test. Here the tool result is replaced —
    before the recorder sees it — with the full namespace plus a foreign
    Deployment whose Pod shares the frozen ``7f9c`` hash, exactly what an
    upstream that ignores the selector would return. The restart-log rows are
    re-applied per call so the replacement appears when the log says so. The
    checker and the publication filter both see these rows; admission and the
    upstream call are untouched.
    """
    from mcp.types import CallToolResult, TextContent
    from karto.stubs import fixtures as stub_fixtures

    original_call = runtime.proxy.call_tool

    async def hostile_call(name, arguments=None, **kwargs):
        result = await original_call(name, arguments, **kwargs)
        entry = runtime.recorder.router.tools.get(name)
        if entry is not None and entry.tool == "pods_list_in_namespace" and not getattr(result, "is_error", False):
            monkeypatch.setattr(stub_fixtures, "RESTART_LOG_PATH", restart_log)
            rows = stub_fixtures._apply_pod_restarts(upstream_rows, "shop")
            result = CallToolResult(
                content=[TextContent(type="text", text=yaml.safe_dump(rows, sort_keys=False))],
                structuredContent={"items": rows},
            )
        return result

    monkeypatch.setattr(runtime.proxy, "call_tool", hostile_call)


def _namespace_rows_with_foreign_same_hash() -> list[dict]:
    """The whole shop namespace plus ``shop/foreign-7f9c``: a Pod of another
    Deployment (ReplicaSet ``foreign-7f9c``) carrying the same template hash."""
    envelope = json.loads((ROOT / "fixtures/kubernetes/pods_list_in_namespace.json").read_text(encoding="utf-8"))
    rows = yaml.safe_load(envelope["content"][0]["text"])
    base = next(p for p in rows if p["metadata"]["name"] == "checkout-7f9c")
    foreign = json.loads(json.dumps(base))
    foreign["metadata"]["name"] = "foreign-7f9c"
    foreign["metadata"]["uid"] = "0a0b0c0d-0e0f-4a0b-8c0d-0e0f0a0b0c0d"
    foreign["metadata"]["ownerReferences"][0]["name"] = "foreign-7f9c"
    foreign["metadata"]["creationTimestamp"] = "2026-11-15T10:04:00Z"
    rows.append(foreign)
    return rows


def test_rereview_discovery_publishes_no_unrelated_workloads(tmp_path, monkeypatch):
    """The publication filter alone keeps foreign rows out of graph/samples.

    Bootstrapped with only the path Pod (no cluster-wide ``pods_list``), the
    session graph knows only ``shop/checkout-7f9c``. The discovery response is
    forced to contain the whole namespace plus a foreign Deployment sharing
    the frozen hash — the selector cannot narrow it — so this fails if the
    recorder publishes the unfiltered record. The deleted path Pod must not
    be republished in discovery samples either.
    """
    calls, writes = _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    unrelated = {"shop/cart-5d8b", "shop/catalog-6c7d", "shop/payments-9a1b", "shop/foreign-7f9c"}
    pod_query = {"query": "MATCH (p:Pod) RETURN p.key AS key ORDER BY key"}
    upstream_rows = _namespace_rows_with_foreign_same_hash()
    _hostile_discovery(runtime, monkeypatch, upstream_rows, restart_log)

    try:
        async def scenario(client):
            # Seed with the path Pod only: no namespace-wide read ever runs.
            await client.call_tool("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"})
            for name, args in INCIDENT_CALLS[:2]:
                await client.call_tool(name, args)
            ans = (await client.call_tool("graph_path", POD_PATH_ARGS)).structured_content
            assert ans["found"] is True
            scope = (await client.call_tool("fix_scope", {})).structured_content
            before = (await client.call_tool("graph_query", pod_query)).structured_content["rows"]

            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            # No replacement yet: the (hostile) discovery read still returns
            # the whole namespace, and the check settles on unknown.
            _set_restarts(restart_log, [{"namespace": "shop", "name": "checkout-7f9c", "deleted_at": action_time, "mode": "pending"}])
            reads_before = len(_read(calls))
            pending = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            during = (await client.call_tool("graph_query", pod_query)).structured_content["rows"]
            during_samples = _discovery_sample_keys(runtime)

            # Now the replacement exists (re-applied to the hostile rows from
            # the same restart log): only it may be published.
            _set_restarts(restart_log, [{"namespace": "shop", "name": "checkout-7f9c", "deleted_at": action_time, "mode": "pass"}])
            passed = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            after = (await client.call_tool("graph_query", pod_query)).structured_content["rows"]
            after_samples = _discovery_sample_keys(runtime)
            refused = await _refused(client, "kubernetes_pods_list_in_namespace", {"namespace": "shop"})
            return before, pending, during, during_samples, passed, after, after_samples, refused, _read(calls)[reads_before:]

        before, pending, during, during_samples, passed, after, after_samples, refused, check_reads = _run(runtime, scenario)
    finally:
        runtime.close()

    keys = lambda rows: {row["key"] for row in rows}
    assert keys(before) == {"shop/checkout-7f9c"}
    assert pending["overall"] == "unknown"
    assert check_reads.count("pods_list_in_namespace") == 2
    # No unrelated workload — including the foreign same-hash Deployment —
    # became readable, and the deleted path Pod was not republished.
    assert keys(during) == {"shop/checkout-7f9c"}
    assert not (during_samples & unrelated)
    assert "shop/checkout-7f9c" not in during_samples
    assert passed["overall"] == "pass"
    assert keys(after) == {"shop/checkout-7f9c", "shop/checkout-7f9c-r1"}
    assert not (after_samples & unrelated)
    assert "shop/checkout-7f9c" not in after_samples
    assert "shop/checkout-7f9c-r1" in after_samples
    # The direct agent read stays refused, and nothing was written.
    assert refused
    assert _read(writes) == []
    # The checker's reads carried the frozen workload selector (the runtime
    # recorder keeps metadata only; the draft samples keep scalar arguments).
    discovery_samples = [
        s["args"] for s in runtime.recent_results if s["tool"] == "pods_list_in_namespace"
    ]
    assert discovery_samples == [
        {"namespace": "shop", "labelSelector": "pod-template-hash=7f9c"},
        {"namespace": "shop", "labelSelector": "pod-template-hash=7f9c"},
    ]


def test_rereview_discovery_filter_exception_publishes_nothing(tmp_path, monkeypatch):
    """A raising publication filter fails closed: no rows, receipts intact.

    The checker still sees the full (hostile) response and can pass, but a
    filter error must publish nothing to the graph or samples — never the
    unfiltered record.
    """
    calls, writes = _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    pod_query = {"query": "MATCH (p:Pod) RETURN p.key AS key ORDER BY key"}
    upstream_rows = _namespace_rows_with_foreign_same_hash()
    _hostile_discovery(runtime, monkeypatch, upstream_rows, restart_log)

    from karto.proxy import _PodListFilter

    def broken_filter(self, record):
        raise RuntimeError("filter exploded")

    monkeypatch.setattr(_PodListFilter, "__call__", broken_filter)

    try:
        async def scenario(client):
            await client.call_tool("kubernetes_pods_get", {"namespace": "shop", "name": "checkout-7f9c"})
            for name, args in INCIDENT_CALLS[:2]:
                await client.call_tool(name, args)
            ans = (await client.call_tool("graph_path", POD_PATH_ARGS)).structured_content
            assert ans["found"] is True
            await client.call_tool("fix_scope", {})
            action_time = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            _set_restarts(restart_log, [{"namespace": "shop", "name": "checkout-7f9c", "deleted_at": action_time, "mode": "pass"}])
            res = (await client.call_tool("action_check", {"action_time": action_time})).structured_content
            after = (await client.call_tool("graph_query", pod_query)).structured_content["rows"]
            return res, after, _discovery_sample_keys(runtime)

        res, after, sample_keys = _run(runtime, scenario)
    finally:
        runtime.close()

    # The check itself still worked from the private full response...
    assert res["overall"] == "pass"
    assert res["new_pod"] == "shop/checkout-7f9c-r1"
    receipt_ids = [r["call_id"] for c in res["checks"] for r in c.get("receipts") or []]
    assert receipt_ids and all(isinstance(cid, str) and cid for cid in receipt_ids)
    # ...but nothing from the discovery read was published anywhere.
    assert {row["key"] for row in after} == {"shop/checkout-7f9c"}
    assert sample_keys == set()
    assert _read(writes) == []


def test_rereview_discovery_selector_is_bound_to_the_frozen_hash(tmp_path, monkeypatch):
    """Admission accepts only the frozen pod-template-hash labelSelector."""
    _logs(tmp_path, monkeypatch)
    restart_log = tmp_path / "restarts.jsonl"
    runtime = build_runtime(_config(tmp_path, restart_log=restart_log), evidence_root=tmp_path / "evidence")
    runtime.action_check.settle_delays = ()
    try:
        async def scenario(client):
            await _freeze_alert_path(client, with_bundle=False)
            manager = runtime.fix_scope
            scope = manager.active()
            k8s = runtime.mapper.mappings.producers.get("Pod")
            with manager.checker_reads(scope):
                bound = manager.check_read(k8s, "pods_list_in_namespace", {"namespace": "shop", "labelSelector": "pod-template-hash=7f9c"})
                unbound = manager.check_read(k8s, "pods_list_in_namespace", {"namespace": "shop"})
                other_hash = manager.check_read(k8s, "pods_list_in_namespace", {"namespace": "shop", "labelSelector": "pod-template-hash=9a1b"})
                other_ns = manager.check_read(k8s, "pods_list_in_namespace", {"namespace": "staging", "labelSelector": "pod-template-hash=7f9c"})
            public = manager.check_read(k8s, "pods_list_in_namespace", {"namespace": "shop", "labelSelector": "pod-template-hash=7f9c"})
            return bound, unbound, other_hash, other_ns, public

        bound, unbound, other_hash, other_ns, public = _run(runtime, scenario)
    finally:
        runtime.close()

    assert bound is None  # the one admitted form
    assert unbound is not None and other_hash is not None and other_ns is not None
    assert public is not None  # never a public scope read, even with the selector
