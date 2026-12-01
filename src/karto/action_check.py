"""Post-action read-only health check (``action_check``) for a frozen fix scope.

Callable after ``fix_scope`` freezes a scope that has a Deployment ``restart``
action target. It runs strictly read-only reads through the proxy (enforced by
``WriteGuard`` and ``FixScopeManager``), and every read is bound to the scope
that froze: before each read the checker proves the scope is still active with
the same scope ID and generation, and it holds ``FixScopeManager.checker_reads``
around the call, so the discovery reads below cannot be made by any other
caller and stop working the moment the scope ends.

* ``pods_list_in_namespace(namespace=<ns>, labelSelector="pod-template-hash=<h>")``
  — checker-only, narrowed upstream to the frozen path Pod's template hash.
  The executable restart is a Pod delete: the ReplicaSet recreates the Pod
  from the same template, so the hash does not roll and the frozen selector
  names the replacement. Only rows whose ReplicaSet owner derives this exact
  Deployment (the ``action_targets.py`` rule) are published to the session
  graph, viewer samples and ``recent_results``; the recorder keeps the call
  ID and timing, never the unrelated rows. Checks that a new Pod of the same
  Deployment exists (a different name from the path Pod, created after
  ``action_time``), that every application container and every restartable
  init-container sidecar is Ready, and that each has ``restartCount == 0``.
* ``events_list(namespace=<ns>, fieldSelector="involvedObject.name=<new pod>")``
  — checker-only, bound to the replacement Pod just discovered. Checks that no
  new ``OOMKilled`` / ``OOMKilling`` / ``BackOff`` / ``CrashLoopBackOff`` Event
  occurred for that Pod since ``action_time``.
* ``alerting_rules_read(operation="get", rule_uid=<uid>)`` — when an ``Alert``
  node is on the frozen path, checks the alert's current state in Grafana and
  requires an evaluation at or after ``action_time``: a pre-action ``normal``
  state is not post-action recovery.

``action_time`` names when the restart actually happened (an ISO-8601
timestamp). The scope's freeze time is never used as a fallback: it predates
the action, and a Pod created in that window would pass as the replacement.
With no action time the check runs no reads and settles on ``"unknown"``.

Missing or unavailable data is always ``"unknown"``, never ``"pass"``: an empty,
null or malformed Event response is missing evidence, not a clean namespace.
Overall result is ``"pass"`` only if every check passes, ``"fail"`` if any check
fails, and ``"unknown"`` otherwise. A bounded settle wait
(``DEFAULT_SETTLE_DELAYS = (3.0, 7.0, 15.0, 20.0)``, up to 45 s across at most
5 read attempts; never unbounded) re-reads only when the result is still
settling (``"unknown"`` because the replacement Pod has not appeared yet, its
container statuses are still starting, an alert is ``pending`` / ``recovering``,
or Grafana last evaluated before the action).

It never retries the action and never writes upstream. The redacted result is
written as a digest-protected ``action_check_NNNN.json`` file in the session
ledger (with its SHA-256 recorded in ``policy.jsonl``) and mirrored into the
scope's handoff folder (``handoff/<scope_id>/``) if that folder already exists,
leaving ``manifest.json`` untouched so any issued token's ``bundle_digest``
stays valid.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from typing import Any

import yaml
from fastmcp.exceptions import ToolError

from .handoff_bundle import append_action_check
from .ledger import SCHEMA_VERSION
from .proxy import _extract_result, _extract_text, _PodListFilter
from .redact import redact_text

# Bounded settle delays in seconds (total 45 s across at most 5 attempts:
# 1 initial read + up to 4 re-reads). Never unbounded.
DEFAULT_SETTLE_DELAYS: tuple[float, ...] = (3.0, 7.0, 15.0, 20.0)

NO_SCOPE = "no_scope"
STALE_SCOPE = "stale_scope"
NO_RESTART_TARGET = "no_restart_target"

ACTION_CHECK_REFUSALS = {
    NO_SCOPE: (
        "action_check refused (no_scope): no fix scope is active; call "
        "fix_scope first (a scope that ended or expired must be frozen "
        "again). No health check was run."
    ),
    STALE_SCOPE: (
        "action_check refused (stale_scope): that scope_id is not the active "
        "fix scope. No health check was run."
    ),
    NO_RESTART_TARGET: (
        "action_check refused (no_restart_target): the active fix scope has "
        "no Deployment restart target with an eligible path Pod to verify. "
        "No health check was run."
    ),
}

ACTION_CHECK_ARGS_ERROR = (
    "action_check takes optional scope_id (a string matching the active fix "
    "scope) and action_time (the moment the restart ran: an ISO-8601 timestamp "
    "with timezone, for example 2026-11-22T09:30:00Z)"
)

ACTION_CHECK_NOTE = (
    "Read-only post-action health check using only the active fix scope's "
    "exact allowed reads. Nothing was written upstream and no action was "
    "retried."
)

# Check names that stand for evidence the reads themselves cannot answer.
ACTION_TIME_CHECK = "action_time"
SCOPE_ACTIVE_CHECK = "scope_active"

ACTION_TIME_MISSING_DETAIL = (
    "no action_time was given and this proxy records no receipt for the "
    "restart: the scope freeze time is not the action time, so a Pod created "
    "before the action could pass as the replacement. Nothing was read. Call "
    "action_check again with action_time set to when the restart ran."
)

SCOPE_ENDED_DETAIL = (
    "the fix scope was not active when this read was due (ended: {reason}): "
    "the check stopped instead of reading outside the frozen scope, so this "
    "result cannot be a pass"
)

TEMPLATE_HASH_MISSING_DETAIL = (
    "the frozen path Pod carries no pod-template-hash label with a ReplicaSet "
    "owner, so Pod discovery cannot be bound to this Deployment's workload: "
    "nothing was read and the check cannot pass"
)

ACTION_CHECK_FAIL_GUIDANCE = (
    "Health check failed. Report the result and receipts plainly to a person "
    "and propose next steps (for example inspecting pod logs/events or "
    "reverting the linked change). Do not retry the restart."
)

ACTION_CHECK_UNKNOWN_GUIDANCE = (
    "Health check is unknown (incomplete or unavailable evidence; missing data "
    "is never pass). Report what is known and what is missing plainly to a "
    "person. Do not retry the restart."
)

ACTION_CHECK_PASS_GUIDANCE = (
    "All post-action health checks passed with receipts. Report the result "
    "plainly; nothing was written by this proxy."
)

ACTION_CHECK_DESCRIPTION = (
    "Run a read-only post-action health check for the ACTIVE fix scope after "
    "a scoped Deployment pod restart. Uses only reads bound to that scope and "
    "generation (private namespace discovery for the restarted Deployment's "
    "Pods, Events filtered to the replacement Pod, and, if an Alert is on the "
    "path, that Alert rule in Grafana). Reports overall pass, fail, or unknown "
    "with per-check receipts (tool, call_id, source_time) and appends a "
    "digest-protected record to the session ledger and handoff folder if it "
    "exists. Missing data is always unknown, never pass: an absent action "
    "time, an unreadable Event response or a scope that ended mid-check is "
    "unknown. Never retries the action and never writes upstream. Arguments: "
    "action_time (ISO-8601 timestamp with timezone of when the restart ran; "
    "required for the checks to run) and optional scope_id (must match the "
    "active scope)."
)

# Container waiting reasons that unambiguously indicate startup/runtime failure.
CONTAINER_FAILURE_REASONS = frozenset(
    {
        "CrashLoopBackOff",
        "ImagePullBackOff",
        "ErrImagePull",
        "CreateContainerConfigError",
        "CreateContainerError",
        "RunContainerError",
        "InvalidImageName",
        "OOMKilled",
    }
)

_ALERT_PASS_STATES = frozenset({"normal", "ok", "inactive", "resolved"})
_ALERT_FAIL_STATES = frozenset({"firing", "alerting"})
_ALERT_SETTLING_STATES = frozenset({"pending", "recovering"})
_ALERT_BAD_HEALTH = frozenset({"error", "nodata", "no_data"})
_ALERT_EVALUATION_KEYS = ("last_evaluation", "lastEvaluation", "lastEvalTime", "evaluatedAt")

_GO_TIMESTAMP_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+([+-]\d{4})\b"
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _format_iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_time(value: Any) -> datetime | None:
    """Parse an ISO-8601 or Go-formatted timestamp with timezone into UTC."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _GO_TIMESTAMP_RE.match(text)
    if match:
        date_part, time_part, offset = match.groups()
        iso = f"{date_part}T{time_part}{offset[:3]}:{offset[3:]}"
        try:
            return datetime.fromisoformat(iso).astimezone(UTC)
        except ValueError:
            return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _pod_deployment(pod: dict[str, Any]) -> tuple[str, str] | None:
    """Derive ``(namespace, deployment_name)`` using the same ReplicaSet +
    ``pod-template-hash`` rule as ``action_targets.py``."""
    meta = pod.get("metadata")
    if not isinstance(meta, dict):
        return None
    namespace = meta.get("namespace")
    labels = meta.get("labels")
    owners = meta.get("ownerReferences")
    if (
        not isinstance(namespace, str)
        or not namespace
        or not isinstance(labels, dict)
        or not isinstance(owners, list)
        or not owners
    ):
        return None
    template_hash = labels.get("pod-template-hash")
    if not isinstance(template_hash, str) or not template_hash:
        return None
    owner = next(
        (ref for ref in owners if isinstance(ref, dict) and ref.get("controller") is True),
        owners[0],
    )
    if not isinstance(owner, dict):
        return None
    if owner.get("kind") != "ReplicaSet":
        return None
    owner_name = owner.get("name")
    if not isinstance(owner_name, str) or not owner_name.endswith("-" + template_hash):
        return None
    dep_name = owner_name[: -(len(template_hash) + 1)]
    return (namespace, dep_name) if dep_name else None


def _select_restart_target(scope: Any) -> tuple[dict[str, Any], str, str, set[str]] | None:
    """Return ``(target, namespace, deployment_name, path_pod_names)`` for the
    first eligible Deployment restart target on the scope, or ``None``."""
    for target in getattr(scope, "action_targets", []) or []:
        if (
            target.get("kind") == "Deployment"
            and "restart" in (target.get("actions") or [])
            and isinstance(target.get("namespace"), str)
            and target["namespace"]
            and isinstance(target.get("name"), str)
            and target["name"]
            and target.get("from")
        ):
            ns = target["namespace"]
            path_pods: set[str] = set()
            for key in target["from"]:
                pod_ns, sep, pod_name = str(key).partition("/")
                if sep and pod_ns == ns and pod_name:
                    path_pods.add(pod_name)
            if path_pods:
                return target, ns, target["name"], path_pods
    return None


def _target_template_hash(scope: Any, target: dict[str, Any]) -> str | None:
    """The frozen path Pod's ``pod-template-hash`` for this restart target.

    A Pod-delete restart recreates the Pod from the same ReplicaSet template,
    so this hash also labels the replacement. Without it on the frozen path
    the checker cannot bind a selector and must not read."""
    keys = {str(key) for key in target.get("from") or []}
    for node in getattr(scope, "nodes", []) or []:
        if node.get("type") != "Pod" or str(node.get("key", "")) not in keys:
            continue
        props = node.get("props") or {}
        template_hash = props.get("template_hash")
        owner_name = props.get("owner_name")
        if (
            props.get("owner_kind") == "ReplicaSet"
            and isinstance(template_hash, str)
            and template_hash
            and isinstance(owner_name, str)
            and owner_name.endswith("-" + template_hash)
        ):
            return template_hash
    return None


def _path_alerts(scope: Any) -> list[dict[str, Any]]:
    """Alert nodes on the frozen path, deduplicated by rule_uid / key."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for node in getattr(scope, "nodes", []) or []:
        if node.get("type") != "Alert":
            continue
        props = node.get("props") or {}
        rule_uid = props.get("rule_uid")
        identity = rule_uid if isinstance(rule_uid, str) and rule_uid else str(node.get("key", ""))
        if identity in seen:
            continue
        seen.add(identity)
        out.append(
            {
                "key": str(node.get("key", "")),
                "rule_uid": rule_uid if isinstance(rule_uid, str) and rule_uid else None,
                "name": props.get("name"),
                "namespace": props.get("namespace"),
                "pod": props.get("pod"),
            }
        )
    return out


def _parse_pods(result: Any) -> list[dict[str, Any]] | None:
    if result is None or getattr(result, "is_error", False):
        return None
    text = _extract_text(result)
    if text is not None:
        stripped = text.strip()
        if not stripped:
            return []
        try:
            loaded = yaml.safe_load(stripped)
        except yaml.YAMLError:
            loaded = None
        if isinstance(loaded, list) and all(isinstance(p, dict) for p in loaded):
            return loaded
        if isinstance(loaded, dict):
            if "error" in loaded:
                return None
            items = loaded.get("items")
            if isinstance(items, list) and all(isinstance(p, dict) for p in items):
                return items
    structured = _extract_result(result)
    if isinstance(structured, list) and all(isinstance(p, dict) for p in structured):
        return structured
    if isinstance(structured, dict):
        if "error" in structured:
            return None
        items = structured.get("items")
        if isinstance(items, list) and all(isinstance(p, dict) for p in items):
            return items
    return None


def _parse_events(result: Any) -> list[dict[str, Any]] | None:
    """Decode an ``events_list`` response into a list of Event dicts.

    ``None`` means the evidence is missing, null or malformed and can only be
    ``unknown``. An empty list is a real, complete "no events" answer: it is
    returned only for the upstream's explicit no-events text or a decoded empty
    list, never for an empty or unparseable body.
    """
    if result is None or getattr(result, "is_error", False):
        return None
    text = _extract_text(result)
    if text is not None:
        stripped = text.strip()
        if stripped.startswith("# No events found"):
            return []
        if stripped:
            try:
                loaded = yaml.safe_load(stripped)
            except yaml.YAMLError:
                loaded = None
            if isinstance(loaded, list) and all(isinstance(e, dict) for e in loaded):
                return loaded
            if isinstance(loaded, dict):
                if "error" in loaded:
                    return None
                items = loaded.get("items")
                if isinstance(items, list) and all(isinstance(e, dict) for e in items):
                    return items
    structured = _extract_result(result)
    if isinstance(structured, list) and all(isinstance(e, dict) for e in structured):
        return structured
    if isinstance(structured, dict):
        if "error" in structured:
            return None
        items = structured.get("items")
        if isinstance(items, list) and all(isinstance(e, dict) for e in items):
            return items
    return None


def _parse_alert(result: Any) -> dict[str, Any] | None:
    if result is None or getattr(result, "is_error", False):
        return None
    payload = _extract_result(result)
    if isinstance(payload, dict) and "error" not in payload:
        return payload
    text = _extract_text(result)
    if text is not None:
        try:
            loaded = json.loads(text)
        except ValueError:
            return None
        if isinstance(loaded, dict) and "error" not in loaded:
            return loaded
    return None


def _receipt(
    server: str | None,
    tool: str,
    call_id: str | None,
    source_time: str | None,
) -> list[dict[str, Any]]:
    if call_id is None:
        return []
    return [
        {
            "server": server,
            "tool": tool,
            "call_id": call_id,
            "source_time": source_time,
        }
    ]


def _pick_new_pod(
    pods: list[dict[str, Any]],
    namespace: str,
    deployment_name: str,
    path_pods: set[str],
    action_dt: datetime,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(pod, creation_iso)`` for the newest replacement Pod of the
    Deployment created after ``action_dt``, or ``(None, None)``."""
    candidates: list[tuple[bool, datetime, str, dict[str, Any], str]] = []
    for pod in pods:
        if _pod_deployment(pod) != (namespace, deployment_name):
            continue
        meta = pod.get("metadata") or {}
        name = meta.get("name")
        if not isinstance(name, str) or not name or name in path_pods:
            continue
        created_raw = meta.get("creationTimestamp")
        created_dt = _parse_time(created_raw)
        if created_dt is None or created_dt <= action_dt:
            continue
        not_terminating = meta.get("deletionTimestamp") is None
        candidates.append((not_terminating, created_dt, name, pod, _format_iso(created_dt)))
    if not candidates:
        return None, None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    _, _, _, chosen, created_iso = candidates[0]
    return chosen, created_iso


def _container_failure_reason(status: dict[str, Any]) -> str | None:
    state = status.get("state")
    if isinstance(state, dict):
        waiting = state.get("waiting")
        if isinstance(waiting, dict):
            reason = waiting.get("reason")
            if isinstance(reason, str) and reason in CONTAINER_FAILURE_REASONS:
                return reason
        terminated = state.get("terminated")
        if isinstance(terminated, dict):
            reason = terminated.get("reason")
            exit_code = terminated.get("exitCode")
            if isinstance(reason, str) and reason in {"OOMKilled", "Error", "StartError"}:
                return reason
            if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
                return f"terminated(exitCode={exit_code})"
    last_state = status.get("lastState")
    if isinstance(last_state, dict):
        terminated = last_state.get("terminated")
        if isinstance(terminated, dict):
            reason = terminated.get("reason")
            if isinstance(reason, str) and reason == "OOMKilled":
                return "OOMKilled"
    return None


def _spec_container_names(spec: dict[str, Any], key: str, *, restartable: bool | None = None) -> list[str]:
    """Container names from ``spec.<key>``, optionally filtered to the
    restartable ones (a native sidecar: ``restartPolicy: Always``)."""
    entries = spec.get(key)
    if not isinstance(entries, list):
        return []
    out: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if restartable is True and entry.get("restartPolicy") != "Always":
            continue
        if restartable is False and entry.get("restartPolicy") == "Always":
            continue
        name = entry.get("name")
        if isinstance(name, str) and name:
            out.append(name)
    return out


def _status_entries(raw: Any) -> tuple[dict[str, dict[str, Any]], bool]:
    """Status dicts of one Pod status list keyed by container name, plus whether
    any entry was unusable (not a dict, or unnamed)."""
    out: dict[str, dict[str, Any]] = {}
    unusable = False
    if not isinstance(raw, list):
        return out, False
    for cs in raw:
        if isinstance(cs, dict) and isinstance(cs.get("name"), str) and cs["name"]:
            out[cs["name"]] = cs
        else:
            unusable = True
    return out, unusable


def _eval_containers(
    pod: dict[str, Any],
    server: str | None,
    call_id: str | None,
    pod_source_time: str | None,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Evaluate ``containers_ready`` and ``restart_count`` on the new Pod.

    Application containers and restartable init-container sidecars (native
    sidecars, which keep running beside the app and gate Pod readiness) are all
    checked. A one-shot init container that already ran is not expected to stay
    Ready. An expected container with no status yet is ``unknown``, not a pass.

    Returns ``(ready_check, restart_check, settling)``.
    """
    status = pod.get("status") if isinstance(pod.get("status"), dict) else {}
    spec = pod.get("spec") if isinstance(pod.get("spec"), dict) else {}
    phase = status.get("phase")
    receipts = _receipt(server, "pods_list_in_namespace", call_id, pod_source_time)

    statuses, unreadable = _status_entries(status.get("containerStatuses"))
    init_statuses, init_unreadable = _status_entries(status.get("initContainerStatuses"))
    unreadable = unreadable or init_unreadable
    app_names = _spec_container_names(spec, "containers")
    sidecar_names = _spec_container_names(spec, "initContainers", restartable=True)
    one_shot = set(_spec_container_names(spec, "initContainers", restartable=False))
    checked = dict(statuses)
    checked.update(
        (name, cs) for name, cs in init_statuses.items() if name not in one_shot
    )
    expected = [name for name in app_names + sidecar_names if name]
    if not expected:
        expected = list(checked)

    if not checked and not expected:
        if phase == "Failed":
            ready_check = {
                "name": "containers_ready",
                "result": "fail",
                "detail": "new pod is in phase Failed with no ready containers",
                "receipts": receipts,
            }
        else:
            ready_check = {
                "name": "containers_ready",
                "result": "unknown",
                "detail": f"containerStatuses not reported yet (phase={phase or 'unknown'})",
                "receipts": receipts,
            }
        restart_check = {
            "name": "restart_count",
            "result": "unknown",
            "detail": "containerStatuses not reported yet; restartCount unavailable",
            "receipts": receipts,
        }
        return ready_check, restart_check, phase != "Failed"

    failures: list[str] = []
    not_ready: list[str] = []
    missing_status: list[str] = []
    restarting: list[str] = []
    waiting_starting = False

    for name in expected:
        cs = checked.get(name)
        if not isinstance(cs, dict):
            missing_status.append(name)
            continue
        fail_reason = _container_failure_reason(cs)
        if fail_reason is not None:
            failures.append(f"{name}: {fail_reason}")
        ready = cs.get("ready")
        if isinstance(ready, bool):
            if not ready:
                not_ready.append(name)
                waiting = (cs.get("state") or {}).get("waiting") if isinstance(cs.get("state"), dict) else None
                wreason = waiting.get("reason") if isinstance(waiting, dict) else None
                if wreason in {"ContainerCreating", "PodInitializing"}:
                    waiting_starting = True
        else:
            missing_status.append(name)

        rc = cs.get("restartCount")
        if isinstance(rc, int) and not isinstance(rc, bool):
            if rc > 0:
                restarting.append(f"{name}={rc}")
        else:
            missing_status.append(name)

    incomplete = bool(missing_status) or unreadable
    settling = False
    if phase == "Failed" or failures:
        ready_result = "fail"
        detail = "; ".join(failures) if failures else "new pod phase is Failed"
    elif incomplete:
        ready_result = "unknown"
        detail = (
            f"incomplete container readiness data ({len(expected) - len(missing_status)}"
            f"/{len(expected)} statuses)"
            + (f", missing: {', '.join(missing_status)}" if missing_status else "")
        )
        settling = True
    elif not_ready:
        if waiting_starting and not restarting:
            ready_result = "unknown"
            detail = f"container(s) still starting: {', '.join(not_ready)}"
            settling = True
        else:
            ready_result = "fail"
            detail = f"container(s) not Ready: {', '.join(not_ready)}"
    else:
        ready_result = "pass"
        detail = f"all {len(expected)} container(s) Ready"

    if restarting:
        restart_result = "fail"
        restart_detail = f"non-zero restartCount: {', '.join(restarting)}"
    elif incomplete:
        restart_result = "unknown"
        restart_detail = (
            f"incomplete container restartCount data ({len(expected) - len(missing_status)}"
            f"/{len(expected)} statuses)"
        )
        settling = True
    else:
        restart_result = "pass"
        restart_detail = f"all {len(expected)} container(s) have restartCount 0"

    return (
        {
            "name": "containers_ready",
            "result": ready_result,
            "detail": detail,
            "receipts": receipts,
        },
        {
            "name": "restart_count",
            "result": restart_result,
            "detail": restart_detail,
            "receipts": receipts,
        },
        settling,
    )


def _event_fields(event: dict[str, Any]) -> tuple[str | None, str | None, str | None, str, str, datetime | None]:
    """Extract ``(namespace, obj_kind, obj_name, reason, message, event_dt)``
    from either kubernetes-mcp-server compact YAML or standard v1 Event dicts."""
    meta = event.get("metadata") if isinstance(event.get("metadata"), dict) else {}
    ns = event.get("Namespace") or meta.get("namespace")
    involved = event.get("InvolvedObject") or event.get("involvedObject") or event.get("regarding")
    obj_kind: str | None = None
    obj_name: str | None = None
    if isinstance(involved, dict):
        obj_kind = involved.get("Kind") or involved.get("kind")
        obj_name = involved.get("Name") or involved.get("name")
    elif isinstance(involved, str) and "/" in involved:
        obj_kind, _, obj_name = involved.partition("/")
    reason = str(event.get("Reason") or event.get("reason") or "")
    message = str(event.get("Message") or event.get("message") or event.get("note") or "")
    ts_raw = (
        event.get("Timestamp")
        or event.get("lastTimestamp")
        or event.get("eventTime")
        or event.get("firstTimestamp")
        or meta.get("creationTimestamp")
    )
    return (
        str(ns) if isinstance(ns, str) and ns else None,
        str(obj_kind) if isinstance(obj_kind, str) and obj_kind else None,
        str(obj_name) if isinstance(obj_name, str) and obj_name else None,
        reason,
        message,
        _parse_time(ts_raw),
    )


def _is_failure_event(reason: str, message: str) -> bool:
    r = reason.lower()
    m = message.lower()
    return (
        r in {"oomkilled", "oomkilling", "backoff", "crashloopbackoff"}
        or "oomkill" in r
        or "backoff" in r
        or "oomkilled" in m
    )


def _eval_events(
    events: list[dict[str, Any]] | None,
    namespace: str,
    new_pod_name: str,
    action_dt: datetime,
    server: str | None,
    call_id: str | None,
    err: str | None,
) -> dict[str, Any]:
    if events is None:
        return {
            "name": "no_failure_events",
            "result": "unknown",
            "detail": err or "events_list unavailable or unreadable",
            "receipts": _receipt(server, "events_list", call_id, None),
        }
    bad: list[tuple[datetime | None, str, str]] = []
    latest_pod_event_dt: datetime | None = None
    for ev in events:
        ev_ns, obj_kind, obj_name, reason, message, ev_dt = _event_fields(ev)
        if ev_ns is not None and ev_ns != namespace:
            continue
        if obj_kind is not None and obj_kind.lower() != "pod":
            continue
        if obj_name != new_pod_name:
            continue
        if ev_dt is not None and ev_dt < action_dt:
            continue
        if ev_dt is not None and (latest_pod_event_dt is None or ev_dt > latest_pod_event_dt):
            latest_pod_event_dt = ev_dt
        if _is_failure_event(reason, message):
            bad.append((ev_dt, reason or "Failure", message))
    if bad:
        bad.sort(key=lambda item: (item[0] or datetime.min.replace(tzinfo=UTC), item[1]), reverse=True)
        latest_bad_dt = bad[0][0]
        reasons = ", ".join(dict.fromkeys(item[1] for item in bad))
        return {
            "name": "no_failure_events",
            "result": "fail",
            "detail": f"failure event(s) for {namespace}/{new_pod_name} since action: {reasons}",
            "receipts": _receipt(
                server,
                "events_list",
                call_id,
                _format_iso(latest_bad_dt) if latest_bad_dt else None,
            ),
        }
    return {
        "name": "no_failure_events",
        "result": "pass",
        "detail": f"no OOMKilled/BackOff events for {namespace}/{new_pod_name} since action",
        "receipts": _receipt(
            server,
            "events_list",
            call_id,
            _format_iso(latest_pod_event_dt) if latest_pod_event_dt else None,
        ),
    }


def _alert_evaluation_time(payload: dict[str, Any]) -> datetime | None:
    """When Grafana last evaluated the rule, from any spelling it uses."""
    for key in _ALERT_EVALUATION_KEYS:
        parsed = _parse_time(payload.get(key))
        if parsed is not None:
            return parsed
    return None


def _eval_alert(
    alert_node: dict[str, Any],
    payload: dict[str, Any] | None,
    server: str | None,
    call_id: str | None,
    err: str | None,
    action_dt: datetime,
) -> tuple[dict[str, Any], bool]:
    """Evaluate Grafana alert state. Returns ``(check_dict, settling)``.

    A passing state only counts as recovery when Grafana evaluated the rule at
    or after the action: a fresh read of a rule that has not been evaluated
    since the restart says nothing about the post-action window.
    """
    rule_uid = alert_node.get("rule_uid") or alert_node.get("key")
    name = f"alert_state:{rule_uid}"
    if payload is None:
        return (
            {
                "name": name,
                "result": "unknown",
                "detail": err or f"Grafana alert rule {rule_uid} unavailable or unreadable",
                "receipts": _receipt(server, "alerting_rules_read", call_id, None),
            },
            False,
        )
    rule_state_raw = payload.get("state")
    health_raw = payload.get("health")
    source_time = next(
        (
            payload[key]
            for key in _ALERT_EVALUATION_KEYS
            if isinstance(payload.get(key), str) and payload[key]
        ),
        None,
    )

    target_ns = alert_node.get("namespace")
    target_alertname = alert_node.get("name")
    instance_states: list[str] = []
    alerts = payload.get("alerts")
    if isinstance(alerts, list):
        for item in alerts:
            if not isinstance(item, dict):
                continue
            labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
            if target_ns and labels.get("namespace") and labels.get("namespace") != target_ns:
                continue
            if target_alertname and labels.get("alertname") and labels.get("alertname") != target_alertname:
                continue
            st = item.get("state")
            if isinstance(st, str) and st.strip():
                instance_states.append(st.strip().lower())
            if source_time is None:
                active_at = item.get("activeAt")
                if isinstance(active_at, str) and active_at:
                    source_time = active_at

    receipts = _receipt(server, "alerting_rules_read", call_id, source_time)
    rule_state = rule_state_raw.strip().lower() if isinstance(rule_state_raw, str) and rule_state_raw.strip() else None
    health = health_raw.strip().lower() if isinstance(health_raw, str) and health_raw.strip() else None

    if rule_state is None and not instance_states:
        return (
            {
                "name": name,
                "result": "unknown",
                "detail": f"Grafana alert rule {rule_uid} returned no state",
                "receipts": receipts,
            },
            False,
        )

    all_states = ([rule_state] if rule_state else []) + instance_states
    if any(s in _ALERT_FAIL_STATES for s in all_states):
        return (
            {
                "name": name,
                "result": "fail",
                "detail": f"Grafana alert {rule_uid} is still firing (state={rule_state or instance_states[0]})",
                "receipts": receipts,
            },
            False,
        )
    if health in _ALERT_BAD_HEALTH:
        return (
            {
                "name": name,
                "result": "unknown",
                "detail": f"Grafana alert {rule_uid} health is {health}",
                "receipts": receipts,
            },
            False,
        )
    if any(s in _ALERT_SETTLING_STATES for s in all_states):
        return (
            {
                "name": name,
                "result": "unknown",
                "detail": f"Grafana alert {rule_uid} is settling (state={rule_state or instance_states[0]})",
                "receipts": receipts,
            },
            True,
        )
    if all(s in _ALERT_PASS_STATES for s in all_states):
        evaluated_at = _alert_evaluation_time(payload)
        if evaluated_at is None:
            return (
                {
                    "name": name,
                    "result": "unknown",
                    "detail": (
                        f"Grafana alert {rule_uid} is {rule_state or instance_states[0]} but "
                        "reports no evaluation time: post-action recovery is unproven"
                    ),
                    "receipts": receipts,
                },
                False,
            )
        if evaluated_at < action_dt:
            return (
                {
                    "name": name,
                    "result": "unknown",
                    "detail": (
                        f"Grafana last evaluated alert {rule_uid} at "
                        f"{_format_iso(evaluated_at)}, before the action at "
                        f"{_format_iso(action_dt)}"
                    ),
                    "receipts": receipts,
                },
                True,
            )
        return (
            {
                "name": name,
                "result": "pass",
                "detail": f"Grafana alert {rule_uid} is {rule_state or instance_states[0]}",
                "receipts": receipts,
            },
            False,
        )
    return (
        {
            "name": name,
            "result": "unknown",
            "detail": f"Grafana alert {rule_uid} has non-passing state {rule_state or instance_states[0]}",
            "receipts": receipts,
        },
        False,
    )


def _overall(checks: list[dict[str, Any]]) -> str:
    if not checks:
        return "unknown"
    results = [check["result"] for check in checks]
    if any(r == "fail" for r in results):
        return "fail"
    if all(r == "pass" for r in results):
        return "pass"
    return "unknown"


class ActionCheckTool:
    """Read-only post-action health check bound to one ``ProxyRuntime``."""

    def __init__(
        self,
        *,
        proxy: Any,
        fix_scope: Any,
        recorder: Any,
        ledger: Any,
        mapper: Any,
        router: Any,
        settle_delays: tuple[float, ...] = DEFAULT_SETTLE_DELAYS,
    ) -> None:
        self.proxy = proxy
        self.fix_scope = fix_scope
        self.recorder = recorder
        self.ledger = ledger
        self.mapper = mapper
        self.router = router
        self.settle_delays = tuple(settle_delays)

    async def _exposed_tool(self, server: str | None, bare_tool: str) -> str | None:
        if not server:
            return None
        for exposed, entry in self.router.tools.items():
            if entry.server == server and entry.tool == bare_tool:
                return exposed
        # Inventory may not have been listed yet in this runtime.
        try:
            await self.proxy.list_tools(run_middleware=False)
        except Exception:
            return None
        for exposed, entry in self.router.tools.items():
            if entry.server == server and entry.tool == bare_tool:
                return exposed
        return None

    async def _call_upstream(
        self,
        scope: Any,
        server: str | None,
        bare_tool: str,
        args: dict[str, Any],
        row_filter: Any = None,
    ) -> tuple[Any, str | None, str | None]:
        """Call one upstream read tool through ``self.proxy`` so ``WriteGuard``,
        ``FixScopeManager``, and ``CallRecorder`` always enforce and record it.

        The read carries this scope's checker admission and only runs while the
        scope is still active with the same ID and generation, so a check whose
        scope ended mid-loop is refused rather than falling back to unscoped
        investigation reads.

        ``row_filter`` (the Pod discovery read) narrows what the recorder
        publishes: only workload-matched rows reach the graph, samples and
        ``recent_results``, while the checker still sees the full response
        and the receipts keep their call IDs.
        """
        if not self.fix_scope.is_live(scope):
            return None, None, "the fix scope ended; the read was not made"
        exposed = await self._exposed_tool(server, bare_tool)
        if exposed is None:
            return None, None, f"{server or 'upstream'}/{bare_tool} is unavailable"
        with self.fix_scope.checker_reads(scope):
            with self.recorder.capture_calls() as captured:
                with self.recorder.filter_rows(row_filter):
                    try:
                        result = await self.proxy.call_tool(exposed, args, run_middleware=True)
                    except Exception:
                        call_id = captured[-1].call_id if captured else None
                        return None, call_id, f"{server}/{bare_tool} read failed or was refused"
        call_id = captured[-1].call_id if captured else None
        return result, call_id, None

    @staticmethod
    def _scope_lost(scope: Any) -> dict[str, Any]:
        return {
            "name": SCOPE_ACTIVE_CHECK,
            "result": "unknown",
            "detail": SCOPE_ENDED_DETAIL.format(reason=scope.ended or "not active"),
            "receipts": [],
        }

    async def _evaluate_once(
        self,
        scope: Any,
        namespace: str,
        deployment_name: str,
        path_pods: set[str],
        template_hash: str,
        alerts: list[dict[str, Any]],
        action_dt: datetime,
    ) -> tuple[list[dict[str, Any]], str | None, bool, bool]:
        """One pass of the checks. Returns ``(checks, new pod, settling, lost)``;
        ``lost`` means the frozen scope ended and the pass stopped reading."""
        checks: list[dict[str, Any]] = []
        settling = False

        k8s_server = self.mapper.mappings.producers.get("Pod")
        pods_res, pods_call_id, pods_err = await self._call_upstream(
            scope,
            k8s_server,
            "pods_list_in_namespace",
            {"namespace": namespace, "labelSelector": f"pod-template-hash={template_hash}"},
            row_filter=_PodListFilter(namespace, deployment_name, path_pods),
        )
        if not self.fix_scope.is_live(scope):
            return [self._scope_lost(scope)], None, False, True
        pods = _parse_pods(pods_res) if pods_err is None else None

        new_pod: dict[str, Any] | None = None
        new_pod_name: str | None = None
        new_pod_created: str | None = None

        if pods is None:
            checks.append(
                {
                    "name": "new_pod_exists",
                    "result": "unknown",
                    "detail": pods_err or "pods_list_in_namespace unavailable or unreadable",
                    "receipts": _receipt(k8s_server, "pods_list_in_namespace", pods_call_id, None),
                }
            )
            checks.append(
                {
                    "name": "containers_ready",
                    "result": "unknown",
                    "detail": "pod list unavailable; container readiness unknown",
                    "receipts": _receipt(k8s_server, "pods_list_in_namespace", pods_call_id, None),
                }
            )
            checks.append(
                {
                    "name": "restart_count",
                    "result": "unknown",
                    "detail": "pod list unavailable; restartCount unknown",
                    "receipts": _receipt(k8s_server, "pods_list_in_namespace", pods_call_id, None),
                }
            )
            checks.append(
                {
                    "name": "no_failure_events",
                    "result": "unknown",
                    "detail": "pod list unavailable; events not checked",
                    "receipts": [],
                }
            )
        else:
            new_pod, new_pod_created = _pick_new_pod(
                pods, namespace, deployment_name, path_pods, action_dt
            )
            if new_pod is None:
                settling = True
                checks.append(
                    {
                        "name": "new_pod_exists",
                        "result": "unknown",
                        "detail": (
                            f"no new pod for Deployment {namespace}/{deployment_name} "
                            f"created after {_format_iso(action_dt)} yet"
                        ),
                        "receipts": _receipt(
                            k8s_server, "pods_list_in_namespace", pods_call_id, None
                        ),
                    }
                )
                checks.append(
                    {
                        "name": "containers_ready",
                        "result": "unknown",
                        "detail": "no new pod yet; container readiness unknown",
                        "receipts": _receipt(
                            k8s_server, "pods_list_in_namespace", pods_call_id, None
                        ),
                    }
                )
                checks.append(
                    {
                        "name": "restart_count",
                        "result": "unknown",
                        "detail": "no new pod yet; restartCount unknown",
                        "receipts": _receipt(
                            k8s_server, "pods_list_in_namespace", pods_call_id, None
                        ),
                    }
                )
                checks.append(
                    {
                        "name": "no_failure_events",
                        "result": "unknown",
                        "detail": "no new pod yet; events not checked",
                        "receipts": [],
                    }
                )
            else:
                new_pod_name = str((new_pod.get("metadata") or {}).get("name") or "")
                pod_status = new_pod.get("status") if isinstance(new_pod.get("status"), dict) else {}
                pod_start = pod_status.get("startTime")
                pod_source_time = (
                    pod_start if isinstance(pod_start, str) and pod_start else new_pod_created
                )
                checks.append(
                    {
                        "name": "new_pod_exists",
                        "result": "pass",
                        "detail": (
                            f"new pod {namespace}/{new_pod_name} created at "
                            f"{new_pod_created} for Deployment {namespace}/{deployment_name}"
                        ),
                        "receipts": _receipt(
                            k8s_server, "pods_list_in_namespace", pods_call_id, new_pod_created
                        ),
                    }
                )
                ready_check, restart_check, pod_settling = _eval_containers(
                    new_pod, k8s_server, pods_call_id, pod_source_time
                )
                settling = settling or pod_settling
                checks.append(ready_check)
                checks.append(restart_check)

                # Events are read for this one Pod, not for the namespace.
                self.fix_scope.bind_checker_events(scope, new_pod_name)
                ev_res, ev_call_id, ev_err = await self._call_upstream(
                    scope,
                    k8s_server,
                    "events_list",
                    {"namespace": namespace, "fieldSelector": f"involvedObject.name={new_pod_name}"},
                )
                if not self.fix_scope.is_live(scope):
                    return (
                        [self._scope_lost(scope)],
                        f"{namespace}/{new_pod_name}" if new_pod_name else None,
                        False,
                        True,
                    )
                events = _parse_events(ev_res) if ev_err is None else None
                checks.append(
                    _eval_events(
                        events, namespace, new_pod_name, action_dt, k8s_server, ev_call_id, ev_err
                    )
                )

        if alerts:
            alert_server = self.mapper.mappings.producers.get("Alert")
            for alert_node in alerts:
                rule_uid = alert_node.get("rule_uid")
                if not rule_uid:
                    checks.append(
                        {
                            "name": f"alert_state:{alert_node.get('key') or 'unknown'}",
                            "result": "unknown",
                            "detail": "path Alert node has no rule_uid; cannot query Grafana",
                            "receipts": [],
                        }
                    )
                    continue
                al_res, al_call_id, al_err = await self._call_upstream(
                    scope,
                    alert_server,
                    "alerting_rules_read",
                    {"operation": "get", "rule_uid": rule_uid},
                )
                if not self.fix_scope.is_live(scope):
                    return (
                        [self._scope_lost(scope)],
                        f"{namespace}/{new_pod_name}" if new_pod_name else None,
                        False,
                        True,
                    )
                al_payload = _parse_alert(al_res) if al_err is None else None
                al_check, al_settling = _eval_alert(
                    alert_node, al_payload, alert_server, al_call_id, al_err, action_dt
                )
                settling = settling or al_settling
                checks.append(al_check)

        return checks, (f"{namespace}/{new_pod_name}" if new_pod_name else None), settling, False

    async def run(
        self, scope_id: Any = None, action_time: Any = None
    ) -> dict[str, Any]:
        if scope_id is not None and (not isinstance(scope_id, str) or not scope_id):
            raise ToolError(ACTION_CHECK_ARGS_ERROR)
        if action_time is not None and not isinstance(action_time, str):
            raise ToolError(ACTION_CHECK_ARGS_ERROR)

        scope = self.fix_scope.active()
        if scope is None:
            raise ToolError(ACTION_CHECK_REFUSALS[NO_SCOPE])
        if scope_id is not None and scope_id != scope.scope_id:
            raise ToolError(ACTION_CHECK_REFUSALS[STALE_SCOPE])

        # The scope freeze time is never used as the action time: it predates
        # the action, so a Pod that already existed when the scope froze would
        # pass as the replacement. Without a real action time nothing is read.
        action_dt: datetime | None = None
        if action_time is not None:
            action_dt = _parse_time(action_time)
            if action_dt is None:
                raise ToolError(ACTION_CHECK_ARGS_ERROR)

        selected = _select_restart_target(scope)
        if selected is None:
            raise ToolError(ACTION_CHECK_REFUSALS[NO_RESTART_TARGET])
        target, namespace, deployment_name, path_pods = selected
        template_hash = _target_template_hash(scope, target)
        alerts = _path_alerts(scope)

        attempts = 0
        new_pod_key: str | None = None
        checks: list[dict[str, Any]] = []
        if action_dt is None:
            checks = [
                {
                    "name": ACTION_TIME_CHECK,
                    "result": "unknown",
                    "detail": ACTION_TIME_MISSING_DETAIL,
                    "receipts": [],
                }
            ]
        elif template_hash is None:
            # Without the frozen hash there is no workload-bound selector, and
            # an unbound namespace read must never run.
            checks = [
                {
                    "name": "new_pod_exists",
                    "result": "unknown",
                    "detail": TEMPLATE_HASH_MISSING_DETAIL,
                    "receipts": [],
                }
            ]
        else:
            # Bounded settle loop: 1 initial pass + at most len(settle_delays) re-reads.
            for idx in range(len(self.settle_delays) + 1):
                attempts = idx + 1
                if not self.fix_scope.is_live(scope):
                    checks = [self._scope_lost(scope)]
                    break
                checks, new_pod_key, settling, lost = await self._evaluate_once(
                    scope, namespace, deployment_name, path_pods, template_hash, alerts, action_dt
                )
                if lost:
                    break
                overall = _overall(checks)
                if overall in ("pass", "fail") or not settling or idx >= len(self.settle_delays):
                    break
                await asyncio.sleep(self.settle_delays[idx])
        overall = _overall(checks)

        receipt_ids = [
            r["call_id"]
            for check in checks
            for r in check.get("receipts") or []
            if isinstance(r.get("call_id"), str)
        ]
        allowed_ids = (scope.scope_id, scope.run_id, *receipt_ids)
        redacted_checks = [
            {
                "name": check["name"],
                "result": check["result"],
                "detail": redact_text(str(check["detail"]), allowed_ids=allowed_ids),
                "receipts": check["receipts"],
            }
            for check in checks
        ]

        checked_at = _now_iso()
        action_time_iso = _format_iso(action_dt) if action_dt is not None else None
        guidance = (
            ACTION_CHECK_PASS_GUIDANCE
            if overall == "pass"
            else ACTION_CHECK_FAIL_GUIDANCE
            if overall == "fail"
            else ACTION_CHECK_UNKNOWN_GUIDANCE
        )
        payload = {
            "schema_version": SCHEMA_VERSION,
            "record": "action_check",
            "session_id": scope.run_id,
            "scope_id": scope.scope_id,
            "generation": scope.generation,
            "checked_at": checked_at,
            "action_time": action_time_iso,
            "target": {
                "kind": "Deployment",
                "api_version": "apps/v1",
                "namespace": namespace,
                "name": deployment_name,
                "action": "restart",
                "path_pods": sorted(f"{namespace}/{p}" for p in path_pods),
            },
            "new_pod": new_pod_key,
            "overall": overall,
            "attempts": attempts,
            "checks": redacted_checks,
            "note": ACTION_CHECK_NOTE,
            "guidance": guidance,
        }
        record, canonical_bytes = self.ledger.record_action_check(payload)
        handoff_updated = append_action_check(
            self.ledger.directory,
            scope.scope_id,
            record["check_file"],
            canonical_bytes,
            record,
        )
        return {
            **record,
            "handoff_updated": handoff_updated,
        }


def register_action_check(proxy: Any, tool: ActionCheckTool) -> Any:
    """Register ``action_check`` as a local tool on the runtime proxy.

    Like ``fix_scope`` and ``handoff_bundle``, it is exempt from the write
    policy only as this function object, and its arguments go through the
    local-tool argument guard (a fixed message, never FastMCP's input echo).
    """

    @proxy.tool(name="action_check", description=ACTION_CHECK_DESCRIPTION)
    async def action_check(
        scope_id: str | None = None,
        action_time: str | None = None,
    ) -> dict:
        return await tool.run(scope_id=scope_id, action_time=action_time)

    return action_check
